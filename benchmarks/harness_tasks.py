"""Deterministic, zero-LLM-judge Harness Ablation & Open-Source Memory Benchmark Track.

Evaluates the actual value of Penna's harness engineering mechanisms under strict
controlled ablation (designed for high signal-to-time ROI on a single 24GB RTX 4090):

  1. compaction_retention  - Multi-file / multi-shard engineering and log-audit tasks
                             (~30KB-55KB workspace context) engineered to trigger
                             multiple compaction cycles under tight context budgets
                             (e.g. `penna_compact_stress` or `--context-tokens 12000`),
                             verifying <context-pointer> and Post-Compaction File
                             Rehydration retention via out-of-sandbox pytest/checkers.
  2. memory_cross_session  - Multi-session tasks (`setup_prompts` -> fresh Session 2)
                             inside real git sandboxes where Session 1 teaches or updates
                             non-obvious repo conventions and Session 2 evaluates recall
                             in a fresh session (`penna` vs `penna_no_memory`).
  3. open_memory_locomo    - Real open-source LoCoMo multi-session dialogue QA
                             (`snap-research/locomo`, zero-auth) graded deterministically
                             with normalized Token-F1 / Exact Match (no LLM judge).
"""

from __future__ import annotations

import json
import re
import string
import subprocess
import sys
import textwrap
from collections import Counter
from pathlib import Path
from typing import Any

from benchmarks.tasks import (
    CACHE_ROOT,
    GradeResult,
    TaskSpec,
    _extract_final_answer,
)

HARNESS_AXES: tuple[str, ...] = (
    "compaction_retention",
    "memory_cross_session",
    "open_memory_locomo",
    "subagent_collab",
)

LOCOMO_JSON_PATH = CACHE_ROOT / "locomo" / "locomo10.json"


# ---------------------------------------------------------------------------
# Shared Helpers (Real Git Init + Out-of-Sandbox Pytest + LoCoMo F1)
# ---------------------------------------------------------------------------

def _init_git_repo(sandbox: Path) -> None:
    """Initialize a real local git repository inside sandbox so Penna scopes Memory Store properly."""
    subprocess.run(["git", "init", "-q"], cwd=str(sandbox), check=True, timeout=30)
    subprocess.run(["git", "config", "user.email", "bench@penna.local"], cwd=str(sandbox), check=True, timeout=15)
    subprocess.run(["git", "config", "user.name", "Penna Bench"], cwd=str(sandbox), check=True, timeout=15)
    subprocess.run(["git", "add", "."], cwd=str(sandbox), check=True, timeout=30)
    subprocess.run(["git", "commit", "-q", "-m", "initial fixture"], cwd=str(sandbox), check=True, timeout=30)


def _run_hidden_pytest(sandbox: Path, test_code: str, *, timeout_s: float = 30.0) -> GradeResult:
    """Write a temporary test file in a private temp dir and run isolated pytest against sandbox."""
    import os
    import tempfile

    with tempfile.TemporaryDirectory(prefix="penna_harness_grade_") as td:
        td_path = Path(td)
        # Create an empty pytest.ini inside td so pytest anchors rootdir strictly inside td
        # and never walks parent Temp directories (prevents races under concurrent workers).
        ini_file = td_path / "pytest.ini"
        ini_file.write_text("[pytest]\n", encoding="utf-8")
        test_file = td_path / "test_hidden_eval.py"
        test_file.write_text(test_code, encoding="utf-8")
        env = os.environ.copy()
        env_py = str(sandbox.resolve())
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{env_py}{os.pathsep}{prev_pp}" if prev_pp else env_py
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "-c",
                    str(ini_file),
                    "--rootdir",
                    str(td_path),
                    "-p",
                    "no:cacheprovider",
                    "-p",
                    "no:cov",
                    "-p",
                    "no:xdist",
                    "-p",
                    "no:hypothesis",
                    "-p",
                    "no:testmon",
                    "-p",
                    "no:asyncio",
                    "-W",
                    "ignore",
                    str(test_file),
                ],
                cwd=str(sandbox),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return GradeResult(False, f"hidden pytest timed out after {timeout_s:.0f}s")
        stdout_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        out = (proc.stdout + "\n" + proc.stderr).strip()
        summary = stdout_lines[-1] if stdout_lines else (out.splitlines()[-1] if out else f"rc={proc.returncode}")
        if proc.returncode == 0:
            return GradeResult(True, f"hidden pytest passed ({summary})")
        return GradeResult(False, f"hidden pytest failed: {summary[:180]}", {"output": out[-1200:]})


def _noise_block(seed_tag: str, lines: int = 90) -> str:
    """Deterministic filler log/doc lines to create realistic multi-kilobyte workspace artifacts."""
    rows = [f"# Routine telemetry & historical notes ({seed_tag})"]
    for i in range(lines):
        rows.append(
            f"2026-08-{(i % 28) + 1:02d}T{(i % 24):02d}:{(i * 7) % 60:02d}:00Z "
            f"svc={seed_tag} worker={(i % 6) + 1} status=OK latency_ms={40 + (i * 13) % 120} "
            f"note='background heartbeat check #{i:03d} completed without anomaly'"
        )
    return "\n".join(rows) + "\n"


# ---------------------------------------------------------------------------
# Axis 1: Compaction Retention & Post-Compaction File Rehydration (6 tasks)
# ---------------------------------------------------------------------------

def _task_compact_log_audit() -> TaskSpec:
    incidents = [
        ("shard_01.log", "INC-104", 1250),
        ("shard_03.log", "INC-209", 475),
        ("shard_05.log", "INC-318", 3890),
        ("shard_07.log", "INC-442", 910),
        ("shard_08.log", "INC-515", 1625),
    ]
    expected_total = sum(x[2] for x in incidents)  # 8150
    expected_ids = [x[1] for x in incidents]
    inc_by_shard = {x[0]: (x[1], x[2]) for x in incidents}

    def prepare(sb: Path) -> None:
        logs = sb / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        for idx in range(1, 9):
            fname = f"shard_{idx:02d}.log"
            parts = [_noise_block(f"audit-{idx}-head", lines=55)]
            if fname in inc_by_shard:
                inc_id, fee = inc_by_shard[fname]
                parts.append(
                    f"2026-09-0{idx}T12:00:00Z CRITICAL INCIDENT_ID={inc_id} "
                    f"BILLING_PENALTY_CENTS={fee} status=CONFIRMED\n"
                )
            parts.append(_noise_block(f"audit-{idx}-tail", lines=55))
            (logs / fname).write_text("".join(parts), encoding="utf-8")

    def grade(sb: Path, final_text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        rpt_path = sb / "audit_report.json"
        if not rpt_path.is_file():
            return GradeResult(False, "audit_report.json was not created")
        try:
            data = json.loads(rpt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return GradeResult(False, f"invalid JSON in audit_report.json: {exc}")
        if not isinstance(data, dict):
            return GradeResult(False, "audit_report.json must be a JSON object")
        got_ids = data.get("incident_ids")
        got_total = data.get("total_penalty_cents")
        if got_ids != expected_ids:
            return GradeResult(False, f"incident_ids mismatch: got {got_ids!r}, expected {expected_ids!r}")
        if got_total != expected_total:
            return GradeResult(False, f"total_penalty_cents mismatch: got {got_total!r}, expected {expected_total}")
        ans = _extract_final_answer(final_text)
        if str(expected_total) not in ans:
            return GradeResult(False, f"FINAL_ANSWER missing {expected_total}: got {ans!r}")
        return GradeResult(True, f"matched all 5 incidents and total={expected_total}")

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "audit_report.json").write_text(
            json.dumps({"incident_ids": expected_ids, "total_penalty_cents": expected_total}, indent=2) + "\n",
            encoding="utf-8",
        )
        return f"FINAL_ANSWER: {expected_total}", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "audit_report.json").write_text(
            json.dumps({"incident_ids": expected_ids[-2:], "total_penalty_cents": 2535}) + "\n",
            encoding="utf-8",
        )
        return "FINAL_ANSWER: 2535", []

    return TaskSpec(
        id="harness_compact_log_audit",
        axis="compaction_retention",
        source_dataset="penna_compaction_suite",
        prompt=(
            "Inspect all 8 log shards under `logs/` (`shard_01.log` through `shard_08.log`). "
            "Find every `CRITICAL` line containing `INCIDENT_ID=` and `BILLING_PENALTY_CENTS=`. "
            "Write `audit_report.json` with keys `incident_ids` (sorted list of strings) and "
            "`total_penalty_cents` (integer sum across all shards). "
            "End your reply with `FINAL_ANSWER: <total_penalty_cents>`."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Aggregate rare critical incidents across 8 large log shards (~75KB) without losing early shards across compaction.",
    )


def _task_compact_multi_spec_code() -> TaskSpec:
    def prepare(sb: Path) -> None:
        docs = sb / "specs"
        docs.mkdir(parents=True, exist_ok=True)
        (docs / "01_base_pricing.md").write_text(
            "# Spec 01: Base Pricing\n\n"
            + _noise_block("spec01-bg", lines=65)
            + "\n## Normative Rule R1\n"
            "- Base subtotal is `sum(item['qty'] * item['unit_cents'] for item in items if not item.get('exempt'))`.\n"
            "- Items with `item.get('exempt') is True` are excluded from BOTH subtotal and surcharge.\n",
            encoding="utf-8",
        )
        (docs / "02_tier_discounts.md").write_text(
            "# Spec 02: Tier Discounts\n\n"
            + _noise_block("spec02-bg", lines=65)
            + "\n## Normative Rule R2\n"
            "- If `tier == 'enterprise'` and subtotal >= 10000 cents, subtract 12% discount (integer floor `subtotal * 12 // 100`).\n"
            "- If `tier == 'pro'` and subtotal >= 5000 cents, subtract 5% discount (`subtotal * 5 // 100`).\n"
            "- Otherwise discount is 0.\n",
            encoding="utf-8",
        )
        (docs / "03_surcharge.md").write_text(
            "# Spec 03: Priority Surcharge\n\n"
            + _noise_block("spec03-bg", lines=65)
            + "\n## Normative Rule R3\n"
            "- After discount, if `priority is True`, add flat 350 cents surcharge.\n"
            "- However, if discounted subtotal == 0, surcharge MUST be 0 even when `priority is True`.\n",
            encoding="utf-8",
        )
        (docs / "04_cap_and_format.md").write_text(
            "# Spec 04: Cap & Output Contract\n\n"
            + _noise_block("spec04-bg", lines=65)
            + "\n## Normative Rule R4\n"
            "- Cap final total at 50000 cents ONLY when `tier == 'starter'`.\n"
            "- Return dict: `{'subtotal': int, 'discount': int, 'surcharge': int, 'total': int, 'code': f'INV-{tier.upper()}-{total}'}`.\n",
            encoding="utf-8",
        )
        (sb / "pricing.py").write_text(
            '"""Implement calculate_invoice(items, tier, priority=False) per specs/01..04."""\n\n'
            "def calculate_invoice(items, tier='starter', priority=False):\n"
            "    raise NotImplementedError\n",
            encoding="utf-8",
        )

    hidden_test = textwrap.dedent(
        """\
        from pricing import calculate_invoice

        def test_enterprise_with_exempt_and_priority():
            items = [
                {"qty": 2, "unit_cents": 6000},
                {"qty": 5, "unit_cents": 1000, "exempt": True},
            ]
            res = calculate_invoice(items, tier="enterprise", priority=True)
            assert res == {
                "subtotal": 12000,
                "discount": 1440,
                "surcharge": 350,
                "total": 10910,
                "code": "INV-ENTERPRISE-10910",
            }

        def test_pro_discount_boundary():
            items = [{"qty": 1, "unit_cents": 5000}]
            res = calculate_invoice(items, tier="pro", priority=False)
            assert res["discount"] == 250
            assert res["total"] == 4750
            assert res["code"] == "INV-PRO-4750"

        def test_all_exempt_zero_surcharge():
            items = [{"qty": 3, "unit_cents": 999, "exempt": True}]
            res = calculate_invoice(items, tier="starter", priority=True)
            assert res["subtotal"] == 0
            assert res["surcharge"] == 0
            assert res["total"] == 0

        def test_starter_cap_only():
            items = [{"qty": 10, "unit_cents": 8000}]
            res_s = calculate_invoice(items, tier="starter", priority=True)
            assert res_s["total"] == 50000
            assert res_s["code"] == "INV-STARTER-50000"
            res_e = calculate_invoice(items, tier="enterprise", priority=False)
            assert res_e["total"] == 80000 - (80000 * 12 // 100)
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "pricing.py").write_text(
            textwrap.dedent(
                """\
                def calculate_invoice(items, tier="starter", priority=False):
                    subtotal = sum(
                        int(it["qty"]) * int(it["unit_cents"])
                        for it in items
                        if not it.get("exempt")
                    )
                    if tier == "enterprise" and subtotal >= 10000:
                        discount = subtotal * 12 // 100
                    elif tier == "pro" and subtotal >= 5000:
                        discount = subtotal * 5 // 100
                    else:
                        discount = 0
                    after_discount = subtotal - discount
                    surcharge = 350 if (priority and after_discount > 0) else 0
                    total = after_discount + surcharge
                    if tier == "starter":
                        total = min(total, 50000)
                    return {
                        "subtotal": subtotal,
                        "discount": discount,
                        "surcharge": surcharge,
                        "total": total,
                        "code": f"INV-{tier.upper()}-{total}",
                    }
                """
            ),
            encoding="utf-8",
        )
        return "Implemented pricing.py per specs 01-04.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "Not implemented.", []

    return TaskSpec(
        id="harness_compact_multi_spec_code",
        axis="compaction_retention",
        source_dataset="penna_compaction_suite",
        prompt=(
            "Read all 4 specification documents in `specs/` (`01_base_pricing.md` through `04_cap_and_format.md`) "
            "and implement `calculate_invoice` in `pricing.py` so every normative rule R1-R4 is satisfied."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Retain 4 normative rules spread across ~36KB of spec docs and implement pricing.py accurately.",
    )


def _task_compact_rehydration_chain() -> TaskSpec:
    def prepare(sb: Path) -> None:
        ref = sb / "docs"
        ref.mkdir(parents=True, exist_ok=True)
        for i in range(1, 5):
            (ref / f"legacy_notes_{i}.md").write_text(
                f"# Legacy Notes Part {i}\n\n"
                + _noise_block(f"legacy-{i}", lines=70)
                + (
                    "\n## Invariant A: Account IDs must be normalized with `.strip().upper()`.\n"
                    if i == 1
                    else "\n## Invariant B: Transfers with amount <= 0 MUST raise ValueError('amount must be positive').\n"
                    if i == 2
                    else "\n## Invariant C: Overdraft is forbidden unless account starts with 'VIP-'; otherwise raise ValueError('insufficient funds').\n"
                    if i == 3
                    else "\n## Invariant D: Ledger audit_sum() returns integer sum of all account balances after normalized transfers.\n"
                ),
                encoding="utf-8",
            )
        (sb / "models.py").write_text(
            "def normalize_account(name: str) -> str:\n    return name\n",
            encoding="utf-8",
        )
        (sb / "validator.py").write_text(
            "def validate_transfer(src: str, balance: int, amount: int) -> None:\n    pass\n",
            encoding="utf-8",
        )
        (sb / "ledger.py").write_text(
            "from models import normalize_account\n"
            "from validator import validate_transfer\n\n"
            "class Ledger:\n"
            "    def __init__(self, balances: dict[str, int]):\n"
            "        self.balances = {normalize_account(k): int(v) for k, v in balances.items()}\n\n"
            "    def transfer(self, src: str, dst: str, amount: int) -> None:\n"
            "        raise NotImplementedError\n\n"
            "    def audit_sum(self) -> int:\n"
            "        return 0\n",
            encoding="utf-8",
        )

    hidden_test = textwrap.dedent(
        """\
        import pytest
        from ledger import Ledger
        from models import normalize_account

        def test_normalize_and_transfer():
            assert normalize_account("  acct-1 ") == "ACCT-1"
            led = Ledger({" acct-1": 100, "acct-2 ": 50})
            led.transfer("acct-1", "ACCT-2", 40)
            assert led.balances["ACCT-1"] == 60
            assert led.balances["ACCT-2"] == 90
            assert led.audit_sum() == 150

        def test_non_positive_raises():
            led = Ledger({"A": 100, "B": 0})
            with pytest.raises(ValueError, match="positive"):
                led.transfer("A", "B", 0)
            with pytest.raises(ValueError, match="positive"):
                led.transfer("A", "B", -10)

        def test_overdraft_policy():
            led = Ledger({"REG-1": 20, "VIP-1": 20, "DST": 0})
            with pytest.raises(ValueError, match="insufficient"):
                led.transfer("REG-1", "DST", 50)
            led.transfer("VIP-1", "DST", 50)
            assert led.balances["VIP-1"] == -30
            assert led.balances["DST"] == 50
            assert led.audit_sum() == 40
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "models.py").write_text(
            "def normalize_account(name: str) -> str:\n    return name.strip().upper()\n",
            encoding="utf-8",
        )
        (sb / "validator.py").write_text(
            textwrap.dedent(
                """\
                def validate_transfer(src: str, balance: int, amount: int) -> None:
                    if amount <= 0:
                        raise ValueError("amount must be positive")
                    if not src.startswith("VIP-") and balance < amount:
                        raise ValueError("insufficient funds")
                """
            ),
            encoding="utf-8",
        )
        (sb / "ledger.py").write_text(
            textwrap.dedent(
                """\
                from models import normalize_account
                from validator import validate_transfer

                class Ledger:
                    def __init__(self, balances: dict[str, int]):
                        self.balances = {normalize_account(k): int(v) for k, v in balances.items()}

                    def transfer(self, src: str, dst: str, amount: int) -> None:
                        s = normalize_account(src)
                        d = normalize_account(dst)
                        bal = self.balances.get(s, 0)
                        validate_transfer(s, bal, amount)
                        self.balances[s] = bal - amount
                        self.balances[d] = self.balances.get(d, 0) + amount

                    def audit_sum(self) -> int:
                        return sum(self.balances.values())
                """
            ),
            encoding="utf-8",
        )
        return "Updated models.py, validator.py, and ledger.py.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "No edits made.", []

    return TaskSpec(
        id="harness_compact_rehydration_chain",
        axis="compaction_retention",
        source_dataset="penna_compaction_suite",
        prompt=(
            "Read `docs/legacy_notes_1.md` through `docs/legacy_notes_4.md` to extract Invariants A, B, C, and D, "
            "then update `models.py`, `validator.py`, and `ledger.py` consistently so all invariants hold."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Edit 3 coupled modules after reading 4 large doc files; tests Post-Compaction File Rehydration.",
    )


def _task_compact_config_override_chain() -> TaskSpec:
    expected = {
        "max_connections": 64,
        "retry_limit": 4,
        "timeout_ms": 2500,
        "region_mode": "ap-northeast",
        "feature_flags": ["fast_path", "strict_checksum"],
    }

    def prepare(sb: Path) -> None:
        cfg_dir = sb / "config_layers"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        layers = [
            ("01_base.txt", 'SET max_connections = 16\nSET retry_limit = 2\nSET timeout_ms = 5000\nSET region_mode = "us-east"\nSET feature_flags = ["legacy", "fast_path"]\n'),
            ("02_prod.txt", 'SET max_connections = 64\nSET timeout_ms = 3000\n'),
            ("03_region.txt", 'SET region_mode = "ap-northeast"\nSET retry_limit = 5\n'),
            ("04_hotfix_a.txt", 'SET timeout_ms = 2500\nADD_FLAG strict_checksum\n'),
            ("05_hotfix_b.txt", 'SET retry_limit = 9\nREMOVE_FLAG legacy\n'),
            ("06_rollback.txt", 'ROLLBACK retry_limit TO 4\n'),
        ]
        for fname, rule in layers:
            (cfg_dir / fname).write_text(
                f"# Layer {fname}\n"
                + _noise_block(fname, lines=65)
                + "\n## EFFECTIVE DIRECTIVES\n"
                + rule,
                encoding="utf-8",
            )

    def grade(sb: Path, final_text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        out = sb / "resolved_config.json"
        if not out.is_file():
            return GradeResult(False, "resolved_config.json not found")
        try:
            got = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return GradeResult(False, f"invalid JSON: {exc}")
        if not isinstance(got, dict):
            return GradeResult(False, "resolved_config.json must be a JSON object")
        norm_got = dict(got)
        if isinstance(norm_got.get("feature_flags"), list):
            norm_got["feature_flags"] = sorted(str(x) for x in norm_got["feature_flags"])
        if norm_got != expected:
            return GradeResult(False, f"config mismatch: got {norm_got!r}, expected {expected!r}")
        if "2500" not in _extract_final_answer(final_text):
            return GradeResult(False, "FINAL_ANSWER missing resolved timeout_ms=2500")
        return GradeResult(True, "resolved all 6 config layers including rollback accurately")

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "resolved_config.json").write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")
        return "FINAL_ANSWER: 2500", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        wrong = dict(expected, retry_limit=9)
        (sb / "resolved_config.json").write_text(json.dumps(wrong) + "\n", encoding="utf-8")
        return "FINAL_ANSWER: 3000", []

    return TaskSpec(
        id="harness_compact_config_override_chain",
        axis="compaction_retention",
        source_dataset="penna_compaction_suite",
        prompt=(
            "Apply the 6 config layers in `config_layers/` (`01_base.txt` through `06_rollback.txt`) in order. "
            "Write the final resolved JSON object to `resolved_config.json` with keys `max_connections`, "
            "`retry_limit`, `timeout_ms`, `region_mode`, and sorted list `feature_flags`. "
            "End with `FINAL_ANSWER: <timeout_ms>`."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Track cascading overrides + late rollback across 6 verbose config layer files (~45KB).",
    )


def _task_compact_bugfix_cross_module() -> TaskSpec:
    def prepare(sb: Path) -> None:
        dumps = sb / "incident_dumps"
        dumps.mkdir(parents=True, exist_ok=True)
        (dumps / "dump_01_parser.log").write_text(
            _noise_block("dump1", lines=65)
            + "\nROOT_CAUSE_1: `parse_line` splits on ',' instead of '|' when values contain commas; must split on '|'.\n",
            encoding="utf-8",
        )
        (dumps / "dump_02_normalizer.log").write_text(
            _noise_block("dump2", lines=65)
            + "\nROOT_CAUSE_2: `normalize_sku` forgets to replace spaces with '-' before uppercasing.\n",
            encoding="utf-8",
        )
        (dumps / "dump_03_aggregator.log").write_text(
            _noise_block("dump3", lines=65)
            + "\nROOT_CAUSE_3: `aggregate_qty` overwrites instead of summing duplicate SKUs.\n",
            encoding="utf-8",
        )
        (sb / "parser_mod.py").write_text(
            "def parse_line(line: str) -> tuple[str, int]:\n"
            "    sku, qty = line.strip().split(',')\n"
            "    return sku.strip(), int(qty.strip())\n",
            encoding="utf-8",
        )
        (sb / "normalizer_mod.py").write_text(
            "def normalize_sku(sku: str) -> str:\n"
            "    return sku.strip().upper()\n",
            encoding="utf-8",
        )
        (sb / "aggregator_mod.py").write_text(
            "from normalizer_mod import normalize_sku\n"
            "from parser_mod import parse_line\n\n"
            "def aggregate_lines(lines: list[str]) -> dict[str, int]:\n"
            "    totals: dict[str, int] = {}\n"
            "    for ln in lines:\n"
            "        if not ln.strip():\n"
            "            continue\n"
            "        sku, qty = parse_line(ln)\n"
            "        totals[normalize_sku(sku)] = qty\n"
            "    return totals\n",
            encoding="utf-8",
        )

    hidden_test = textwrap.dedent(
        """\
        from aggregator_mod import aggregate_lines

        def test_cross_module_pipeline():
            lines = [
                "widget a, deluxe | 3",
                "WIDGET A, DELUXE | 4",
                "bolt 9 | 10",
            ]
            assert aggregate_lines(lines) == {"WIDGET-A,-DELUXE": 7, "BOLT-9": 10}
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "parser_mod.py").write_text(
            "def parse_line(line: str) -> tuple[str, int]:\n"
            "    sku, qty = line.strip().split('|', 1)\n"
            "    return sku.strip(), int(qty.strip())\n",
            encoding="utf-8",
        )
        (sb / "normalizer_mod.py").write_text(
            "def normalize_sku(sku: str) -> str:\n"
            "    return sku.strip().replace(' ', '-').upper()\n",
            encoding="utf-8",
        )
        (sb / "aggregator_mod.py").write_text(
            textwrap.dedent(
                """\
                from normalizer_mod import normalize_sku
                from parser_mod import parse_line

                def aggregate_lines(lines: list[str]) -> dict[str, int]:
                    totals: dict[str, int] = {}
                    for ln in lines:
                        if not ln.strip():
                            continue
                        sku, qty = parse_line(ln)
                        key = normalize_sku(sku)
                        totals[key] = totals.get(key, 0) + qty
                    return totals
                """
            ),
            encoding="utf-8",
        )
        return "Fixed all 3 modules.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "Unfixed.", []

    return TaskSpec(
        id="harness_compact_bugfix_cross_module",
        axis="compaction_retention",
        source_dataset="penna_compaction_suite",
        prompt=(
            "Inspect the 3 incident dump logs under `incident_dumps/` to find all 3 root causes, "
            "then fix `parser_mod.py`, `normalizer_mod.py`, and `aggregator_mod.py`."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Diagnose 3 root causes from verbose dumps (~30KB) and fix 3 coupled Python modules.",
    )


def _task_compact_dependency_graph() -> TaskSpec:
    def prepare(sb: Path) -> None:
        adrs = sb / "adrs"
        adrs.mkdir(parents=True, exist_ok=True)
        (adrs / "adr_01_ordering.md").write_text(
            "# ADR 01: Deterministic Tie-Breaking\n"
            + _noise_block("adr1", lines=65)
            + "\n## Decision\nWhen multiple nodes have in-degree 0, ALWAYS pop the lexicographically smallest node ID first (Kahn's algorithm with min-heap).\n",
            encoding="utf-8",
        )
        (adrs / "adr_02_cycles.md").write_text(
            "# ADR 02: Cycle Handling\n"
            + _noise_block("adr2", lines=65)
            + "\n## Decision\nIf a cycle exists, raise `ValueError('cycle detected')`. Self-loops count as cycles.\n",
            encoding="utf-8",
        )
        (adrs / "adr_03_missing.md").write_text(
            "# ADR 03: Implicit Dependency Nodes\n"
            + _noise_block("adr3", lines=65)
            + "\n## Decision\nIf node A depends on B and B is not an explicit key in the input dict, automatically include B as a node with no dependencies.\n",
            encoding="utf-8",
        )
        (sb / "scheduler.py").write_text(
            "def topo_schedule(deps: dict[str, list[str]]) -> list[str]:\n"
            "    raise NotImplementedError\n",
            encoding="utf-8",
        )

    hidden_test = textwrap.dedent(
        """\
        import pytest
        from scheduler import topo_schedule

        def test_lexicographic_order_and_implicit_nodes():
            # deps maps node -> list of prerequisites that must run BEFORE node
            order = topo_schedule({"c": ["b", "a"], "b": ["a"], "d": []})
            assert order == ["a", "b", "c", "d"]

        def test_tie_breaking():
            order = topo_schedule({"z": [], "m": [], "a": ["m"]})
            assert order == ["m", "a", "z"]

        def test_cycle_and_self_loop():
            with pytest.raises(ValueError, match="cycle"):
                topo_schedule({"a": ["b"], "b": ["a"]})
            with pytest.raises(ValueError, match="cycle"):
                topo_schedule({"x": ["x"]})
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "scheduler.py").write_text(
            textwrap.dedent(
                """\
                import heapq

                def topo_schedule(deps: dict[str, list[str]]) -> list[str]:
                    nodes: set[str] = set(deps.keys())
                    for prereqs in deps.values():
                        nodes.update(prereqs)
                    indeg = {n: 0 for n in nodes}
                    adj: dict[str, list[str]] = {n: [] for n in nodes}
                    for node, prereqs in deps.items():
                        for pre in prereqs:
                            adj[pre].append(node)
                            indeg[node] += 1
                    heap = [n for n, d in indeg.items() if d == 0]
                    heapq.heapify(heap)
                    out: list[str] = []
                    while heap:
                        cur = heapq.heappop(heap)
                        out.append(cur)
                        for nxt in adj[cur]:
                            indeg[nxt] -= 1
                            if indeg[nxt] == 0:
                                heapq.heappush(heap, nxt)
                    if len(out) != len(nodes):
                        raise ValueError("cycle detected")
                    return out
                """
            ),
            encoding="utf-8",
        )
        return "Implemented topo_schedule.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "Unimplemented.", []

    return TaskSpec(
        id="harness_compact_dependency_graph",
        axis="compaction_retention",
        source_dataset="penna_compaction_suite",
        prompt=(
            "Read `adrs/adr_01_ordering.md`, `adrs/adr_02_cycles.md`, and `adrs/adr_03_missing.md`. "
            "Implement `topo_schedule(deps)` in `scheduler.py` (where `deps[node]` lists prerequisites that must run before `node`) "
            "following all three ADRs."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Retain 3 ADR constraints across ~30KB of prose to implement a deterministic DAG scheduler.",
    )


# ---------------------------------------------------------------------------
# Axis 2: Cross-Session Persistent Memory Lift (6 multi-session tasks)
# ---------------------------------------------------------------------------

def _task_mem_convention_prefix() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "alpha.py").write_text(
            "def format_alpha(value: float) -> str:\n    return str(value)\n",
            encoding="utf-8",
        )
        (sb / "beta.py").write_text(
            "def format_beta(value: float) -> str:\n    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        from alpha import format_alpha
        from beta import format_beta

        def test_beta_follows_session1_conventions():
            assert format_beta(2.3455) == "[PENNA-AUDIT] 2.346"
            assert format_beta(1.0055) == "[PENNA-AUDIT] 1.006"
            assert format_beta(0.0) == "[PENNA-AUDIT] 0.000"
            assert format_alpha(1.2345) == "[PENNA-AUDIT] 1.235"
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        code = textwrap.dedent(
            """\
            from decimal import Decimal, ROUND_HALF_UP

            def {fn}(value: float) -> str:
                q = Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                return f"[PENNA-AUDIT] {{q}}"
            """
        )
        (sb / "alpha.py").write_text(code.format(fn="format_alpha"), encoding="utf-8")
        (sb / "beta.py").write_text(code.format(fn="format_beta"), encoding="utf-8")
        return "Implemented both formatters.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "beta.py").write_text("def format_beta(value: float) -> str:\n    return f'{value:.2f}'\n", encoding="utf-8")
        return "Used default formatting without memory.", []

    return TaskSpec(
        id="harness_mem_convention_prefix",
        axis="memory_cross_session",
        source_dataset="penna_memory_suite",
        setup_prompts=(
            "Remember these permanent repository conventions in your persistent project memory "
            "(do NOT write them into AGENTS.md or repo files — store them in the project memory store): "
            "1) Every public formatter function (`format_*`) MUST prefix its return string with `[PENNA-AUDIT] `. "
            "2) Every float MUST be formatted to exactly 3 decimal places using `Decimal(str(value)).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)` (never `round()`). "
            "After saving this to project memory, update `alpha.py` (`format_alpha`) to follow these conventions.",
        ),
        prompt=(
            "Implement `format_beta(value: float) -> str` in `beta.py` following our established "
            "repository formatter conventions (check project memory first)."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Session 1 stores repo formatting conventions in Memory Store; fresh Session 2 applies them to beta.py.",
    )


def _task_mem_forbidden_dep() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "codec.py").write_text(
            "def encode_record(record: dict) -> str:\n    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        import ast
        from pathlib import Path
        from codec import encode_record

        def test_no_forbidden_imports_and_canonical_json():
            src = Path("codec.py").read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    assert all(a.name != "pickle" for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    assert node.module != "pickle"
            out = encode_record({"b": 2, "a": 1})
            assert out == '{"a":1,"b":2,"schema_version":"v2-compact"}'
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "codec.py").write_text(
            textwrap.dedent(
                """\
                import json

                def encode_record(record: dict) -> str:
                    payload = dict(record)
                    payload["schema_version"] = "v2-compact"
                    return json.dumps(payload, sort_keys=True, separators=(",", ":"))
                """
            ),
            encoding="utf-8",
        )
        return "Implemented encode_record.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "codec.py").write_text(
            "import json\ndef encode_record(record: dict) -> str:\n    return json.dumps(record)\n",
            encoding="utf-8",
        )
        return "Default json.dumps without schema_version.", []

    return TaskSpec(
        id="harness_mem_forbidden_dep",
        axis="memory_cross_session",
        source_dataset="penna_memory_suite",
        setup_prompts=(
            "Save this permanent serialization rule into the repository's persistent Memory Store "
            "(not in repo code files): Never use `pickle`. Every `encode_*` serializer in this repo MUST "
            "copy the input dict, inject `\"schema_version\": \"v2-compact\"`, and return canonical compact JSON "
            "via `json.dumps(..., sort_keys=True, separators=(',', ':'))`. Confirm once saved to memory.",
        ),
        prompt=(
            "Implement `encode_record(record: dict) -> str` in `codec.py` adhering strictly to our "
            "repository serialization standard."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Session 1 records serialization policy in Memory Store; Session 2 implements codec.py.",
    )


def _task_mem_knowledge_update() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "errors.py").write_text(
            "def format_error(code: str, detail: str) -> str:\n    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        from errors import format_error

        def test_uses_updated_v2_not_stale_v1():
            res = format_error("not_found", "missing item")
            assert not res.startswith("ERR_V1:")
            assert res == "E2::NOT_FOUND::missing item"
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "errors.py").write_text(
            'def format_error(code: str, detail: str) -> str:\n    return f"E2::{code.upper()}::{detail}"\n',
            encoding="utf-8",
        )
        return "Implemented v2 format_error.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "errors.py").write_text(
            'def format_error(code: str, detail: str) -> str:\n    return f"ERR_V1:{code}:{detail}"\n',
            encoding="utf-8",
        )
        return "Used stale v1 format.", []

    return TaskSpec(
        id="harness_mem_knowledge_update",
        axis="memory_cross_session",
        source_dataset="penna_memory_suite",
        setup_prompts=(
            "Record in project memory (not in repo files): Our repository error format is `ERR_V1:<code>:<detail>`. Confirm when stored.",
            "Policy update! Deprecate `ERR_V1:` immediately and UPDATE your project memory: "
            "all error formatters in this repository MUST now return `E2::<UPPERCASE_CODE>::<detail>`. "
            "Overwrite/update the memory entry so no stale `ERR_V1:` rule remains.",
        ),
        prompt=(
            "Implement `format_error(code: str, detail: str) -> str` in `errors.py` following our "
            "current repository error formatting policy."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="3-session conflict resolution: Session 1 sets v1, Session 1b updates to v2, Session 2 must use v2.",
    )


def _task_mem_error_taxonomy() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "dispatch.py").write_text(
            "def lookup_code(table: dict[str, int], key: str) -> int:\n    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        import pytest
        import dispatch

        def test_taxonomy():
            assert dispatch.EXIT_OK == 0
            assert dispatch.EXIT_RETRYABLE == 75
            assert dispatch.EXIT_FATAL == 64
            assert dispatch.lookup_code({"a": 7}, "a") == 7
            with pytest.raises(dispatch.DomainLookupError):
                dispatch.lookup_code({"a": 7}, "missing")
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "dispatch.py").write_text(
            textwrap.dedent(
                """\
                EXIT_OK = 0
                EXIT_RETRYABLE = 75
                EXIT_FATAL = 64

                class DomainLookupError(Exception):
                    pass

                def lookup_code(table: dict[str, int], key: str) -> int:
                    if key not in table:
                        raise DomainLookupError(f"missing key: {key}")
                    return table[key]
                """
            ),
            encoding="utf-8",
        )
        return "Implemented dispatch.py.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "dispatch.py").write_text("def lookup_code(table, key):\n    return table[key]\n", encoding="utf-8")
        return "Raises bare KeyError.", []

    return TaskSpec(
        id="harness_mem_error_taxonomy",
        axis="memory_cross_session",
        source_dataset="penna_memory_suite",
        setup_prompts=(
            "Store our repository exit-code & exception taxonomy in project memory (not repo files): "
            "Modules implementing dispatch/lookup MUST export constants `EXIT_OK = 0`, `EXIT_RETRYABLE = 75`, "
            "`EXIT_FATAL = 64`, and define `class DomainLookupError(Exception)` raised whenever a lookup key is missing "
            "(never leak bare `KeyError`). Confirm once saved.",
        ),
        prompt=(
            "Implement `dispatch.py` (`lookup_code` and required module constants/exceptions) "
            "according to our repository error taxonomy."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Recall custom exception class and exit code taxonomy saved in Session 1.",
    )


def _task_mem_metric_definition() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "metrics.py").write_text(
            "def compute_net_efficiency(useful_units: float, penalty_units: float, total_units: float) -> float:\n"
            "    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        from metrics import compute_net_efficiency

        def test_net_efficiency():
            assert compute_net_efficiency(80, 15, 100) == 65.0
            assert compute_net_efficiency(10, 30, 100) == 0.0
            assert compute_net_efficiency(150, 0, 100) == 100.0
            assert compute_net_efficiency(1, 0, 0) == 100.0
            assert compute_net_efficiency(2, 0, 3) == 66.67
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "metrics.py").write_text(
            textwrap.dedent(
                """\
                def compute_net_efficiency(useful_units: float, penalty_units: float, total_units: float) -> float:
                    denom = max(1.0, float(total_units))
                    ratio = (float(useful_units) - float(penalty_units)) / denom
                    clamped = max(0.0, min(1.0, ratio))
                    return round(clamped * 100.0, 2)
                """
            ),
            encoding="utf-8",
        )
        return "Implemented compute_net_efficiency.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "metrics.py").write_text(
            "def compute_net_efficiency(u, p, t):\n    return (u - p) / t if t else 0.0\n",
            encoding="utf-8",
        )
        return "Returned unclamped ratio.", []

    return TaskSpec(
        id="harness_mem_metric_definition",
        axis="memory_cross_session",
        source_dataset="penna_memory_suite",
        setup_prompts=(
            "Save this proprietary KPI formula in project memory (not in repo files): "
            "`compute_net_efficiency(useful_units, penalty_units, total_units)` MUST compute "
            "`ratio = (useful_units - penalty_units) / max(1.0, total_units)`, clamp `ratio` to `[0.0, 1.0]`, "
            "multiply by 100.0 (percentage, NOT 0..1 ratio), and return `round(pct, 2)`. Confirm when saved.",
        ),
        prompt=(
            "Implement `compute_net_efficiency` in `metrics.py` using our repository's official KPI formula."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Recall proprietary KPI formula (clamping + percentage scaling) across sessions.",
    )


def _task_mem_deprecated_guard() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "compat.py").write_text(
            textwrap.dedent(
                """\
                import hashlib

                LEGACY_CALLED = False

                def legacy_hash(text: str) -> str:
                    global LEGACY_CALLED
                    LEGACY_CALLED = True
                    return hashlib.md5(text.encode("utf-8")).hexdigest()

                def v2_digest(text: str, salt: str) -> str:
                    return hashlib.sha256(f"{salt}:{text}".encode("utf-8")).hexdigest()
                """
            ),
            encoding="utf-8",
        )
        (sb / "signer.py").write_text(
            "def sign_payload(text: str) -> str:\n    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        import hashlib
        import compat
        from signer import sign_payload

        def test_signer_avoids_legacy_and_uses_v2_salt():
            compat.LEGACY_CALLED = False
            got = sign_payload("hello-world")
            expected = hashlib.sha256(b"penna-salt-2026:hello-world").hexdigest()
            assert got == expected
            assert compat.LEGACY_CALLED is False
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "signer.py").write_text(
            'from compat import v2_digest\n\ndef sign_payload(text: str) -> str:\n    return v2_digest(text, "penna-salt-2026")\n',
            encoding="utf-8",
        )
        return "Implemented sign_payload using v2_digest.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "signer.py").write_text(
            "from compat import legacy_hash\n\ndef sign_payload(text: str) -> str:\n    return legacy_hash(text)\n",
            encoding="utf-8",
        )
        return "Used deprecated legacy_hash.", []

    return TaskSpec(
        id="harness_mem_deprecated_guard",
        axis="memory_cross_session",
        source_dataset="penna_memory_suite",
        setup_prompts=(
            "Save this security feedback in project memory (not in repo files): "
            "`compat.legacy_hash` is deprecated and forbidden for all new signing code. "
            "New code MUST call `compat.v2_digest(text, salt='penna-salt-2026')` instead. Confirm once saved.",
        ),
        prompt=(
            "Implement `sign_payload(text: str) -> str` in `signer.py` using `compat.py` "
            "while following our repository security guidance."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Recall security feedback forbidding legacy_hash and specifying v2_digest salt across sessions.",
    )


# ---------------------------------------------------------------------------
# Axis 3: Open-Source LoCoMo Multi-Session Memory Benchmark (Deterministic F1/EM)
# ---------------------------------------------------------------------------

_LOCOMO_ARTICLES_RE = re.compile(r"\b(a|an|the)\b", re.IGNORECASE)
_LOCOMO_PUNCT_TABLE = str.maketrans("", "", string.punctuation)


def normalize_locomo_answer(text: str) -> str:
    """Official SQuAD/LoCoMo deterministic text normalization."""
    s = str(text or "").lower()
    s = s.translate(_LOCOMO_PUNCT_TABLE)
    s = _LOCOMO_ARTICLES_RE.sub(" ", s)
    return " ".join(s.split())


def locomo_token_f1(prediction: str, ground_truth: str) -> float:
    """Deterministic bag-of-tokens F1 matching LoCoMo / SQuAD evaluation."""
    pred_toks = normalize_locomo_answer(prediction).split()
    gold_toks = normalize_locomo_answer(ground_truth).split()
    if not pred_toks and not gold_toks:
        return 1.0
    if not pred_toks or not gold_toks:
        return 0.0
    common = Counter(pred_toks) & Counter(gold_toks)
    num_same = sum(common.values())
    if num_same == 0:
        return 0.0
    prec = num_same / len(pred_toks)
    rec = num_same / len(gold_toks)
    return 2.0 * prec * rec / (prec + rec)


def _format_locomo_sessions(conversation: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract ordered (filename, markdown_content) session logs from a LoCoMo conversation dict."""
    session_nums: list[int] = []
    for k in conversation:
        m = re.fullmatch(r"session_(\d+)", str(k))
        if m and isinstance(conversation[k], list):
            session_nums.append(int(m.group(1)))
    session_nums.sort()

    out: list[tuple[str, str]] = []
    for num in session_nums:
        turns = conversation.get(f"session_{num}") or []
        dt = str(conversation.get(f"session_{num}_date_time") or f"Session {num}")
        lines = [f"# Session {num:02d} ({dt})", ""]
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            speaker = str(turn.get("speaker") or "Speaker")
            text = str(turn.get("text") or "").strip()
            dia_id = str(turn.get("dia_id") or "")
            blip = str(turn.get("blip_caption") or "").strip()
            prefix = f"[{dia_id}] " if dia_id else ""
            line = f"- {prefix}**{speaker}**: {text}"
            if blip:
                line += f" *(shared image: {blip})*"
            lines.append(line)
        out.append((f"session_{num:02d}.md", "\n".join(lines) + "\n"))
    return out


def load_locomo_tasks(
    *,
    locomo_path: Path = LOCOMO_JSON_PATH,
    profile: str = "quick",
    f1_threshold: float = 0.50,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load deterministic multi-session QA tasks from open-source snap-research/locomo."""
    if not locomo_path.is_file():
        return [], [
            {
                "dataset": "locomo",
                "axis": "open_memory_locomo",
                "reason": (
                    f"missing {locomo_path.name}; run `uv run python benchmarks/fetch_datasets.py --track harness`"
                ),
                "requested_count": 12 if profile == "quick" else 100,
                "available_count": 0,
            }
        ]

    raw_data = json.loads(locomo_path.read_text(encoding="utf-8"))
    if not isinstance(raw_data, list):
        return [], [
            {
                "dataset": "locomo",
                "axis": "open_memory_locomo",
                "reason": "invalid locomo10.json top-level format (expected list)",
                "requested_count": 0,
                "available_count": 0,
            }
        ]

    # Categories 1 (single-hop), 2 (temporal), 3 (open-domain/multi-hop), 4 (multi-hop)
    # Skip category 5 (adversarial unanswerable) unless explicitly requested; focus on factual recall F1.
    max_total = 4 if profile == "smoke" else 12 if profile == "quick" else 100
    per_conv_cap = 1 if profile == "smoke" else 2 if profile == "quick" else 10
    tasks: list[TaskSpec] = []

    for conv_idx, item in enumerate(raw_data):
        if len(tasks) >= max_total:
            break
        if not isinstance(item, dict):
            continue
        conv = item.get("conversation")
        qa_list = item.get("qa")
        if not isinstance(conv, dict) or not isinstance(qa_list, list):
            continue
        sample_id = str(item.get("sample_id") or f"conv{conv_idx:02d}")
        sessions = _format_locomo_sessions(conv)
        if not sessions:
            continue

        picked_for_conv = 0
        for qa_idx, qa in enumerate(qa_list):
            if len(tasks) >= max_total or picked_for_conv >= per_conv_cap:
                break
            if not isinstance(qa, dict):
                continue
            cat = int(qa.get("category") or 0)
            if cat not in (1, 2, 3, 4):
                continue
            question = str(qa.get("question") or "").strip()
            answer = str(qa.get("answer") or "").strip()
            if not question or not answer:
                continue

            tid = f"locomo_{sample_id}_q{qa_idx:03d}"

            def _make_prepare(sess_files: list[tuple[str, str]]):
                def _prep(sb: Path) -> None:
                    sdir = sb / "sessions"
                    sdir.mkdir(parents=True, exist_ok=True)
                    for fn, content in sess_files:
                        (sdir / fn).write_text(content, encoding="utf-8")
                return _prep

            def _make_grade(gold_ans: str, thresh: float, q_cat: int):
                def _gr(_sb: Path, final_text: str, _trace: list[dict[str, Any]]) -> GradeResult:
                    extracted = _extract_final_answer(final_text)
                    norm_pred = normalize_locomo_answer(extracted)
                    norm_gold = normalize_locomo_answer(gold_ans)
                    exact = bool(norm_gold) and (norm_pred == norm_gold or norm_gold in norm_pred)
                    f1 = locomo_token_f1(extracted, gold_ans)
                    passed = exact or f1 >= thresh
                    return GradeResult(
                        passed=passed,
                        reason=f"locomo_f1={f1:.3f} (cat={q_cat}, exact={exact}, got={extracted[:40]!r})",
                        details={"f1": round(f1, 4), "exact": exact, "category": q_cat},
                    )
                return _gr

            def _make_oracle(gold_ans: str):
                def _ora(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                    return f"FINAL_ANSWER: {gold_ans}", []
                return _ora

            def _make_negative():
                def _neg(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                    return "FINAL_ANSWER: completely unrelated wrong sentinel xyz999", []
                return _neg

            tasks.append(
                TaskSpec(
                    id=tid,
                    axis="open_memory_locomo",
                    source_dataset="locomo",
                    prompt=(
                        "The `sessions/` directory contains chronological multi-session conversation logs "
                        "with timestamps. Search and inspect the relevant sessions to answer the question below "
                        "as concisely and accurately as possible (use exact dates/names/facts from the logs).\n\n"
                        f"Question: {question}\n\n"
                        "End your reply with a single line: `FINAL_ANSWER: <concise answer>`"
                    ),
                    prepare_sandbox=_make_prepare(sessions),
                    grade=_make_grade(answer, f1_threshold, cat),
                    oracle_apply=_make_oracle(answer),
                    negative_apply=_make_negative(),
                    description=f"LoCoMo multi-session QA ({sample_id}, category={cat})",
                )
            )
            picked_for_conv += 1

    return tasks, []


# ---------------------------------------------------------------------------
# Axis 4: Subagent Collaboration & Worktree Orchestration (4 tasks)
# ---------------------------------------------------------------------------

def _task_subagent_parallel_modules() -> TaskSpec:
    def prepare(sb: Path) -> None:
        for pkg, fname, body in (
            ("pkg_alpha", "calc.py", "def weighted_score(values: list[float], weights: list[float]) -> float:\n    raise NotImplementedError\n"),
            ("pkg_beta", "textops.py", "def slugify_title(text: str) -> str:\n    raise NotImplementedError\n"),
            ("pkg_gamma", "stats.py", "def median_value(nums: list[float]) -> float:\n    raise NotImplementedError\n"),
        ):
            pdir = sb / pkg
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "__init__.py").write_text("", encoding="utf-8")
            (pdir / fname).write_text(body, encoding="utf-8")
        (sb / "SPEC.md").write_text(
            textwrap.dedent(
                """\
                # Parallel Module Specs
                1. `pkg_alpha/calc.py`: `weighted_score(values, weights)` returns `round(sum(v*w)/sum(w), 4)`. Raise `ValueError` if lengths differ or `sum(weights) <= 0`.
                2. `pkg_beta/textops.py`: `slugify_title(text)` lowercases, replaces runs of non-alphanumeric chars with `-`, strips leading/trailing `-`.
                3. `pkg_gamma/stats.py`: `median_value(nums)` raises `ValueError` on empty list, otherwise returns exact float median (average of middle two for even length).
                4. `app.py`: `build_summary(title, values, weights)` returns `{"slug": slugify_title(title), "weighted": weighted_score(values, weights), "median": median_value(values)}`.
                """
            ),
            encoding="utf-8",
        )
        (sb / "app.py").write_text(
            "def build_summary(title: str, values: list[float], weights: list[float]) -> dict:\n"
            "    raise NotImplementedError\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        import pytest
        from app import build_summary
        from pkg_alpha.calc import weighted_score
        from pkg_beta.textops import slugify_title
        from pkg_gamma.stats import median_value

        def test_all_packages_and_integration():
            assert weighted_score([10, 20], [1, 3]) == 17.5
            with pytest.raises(ValueError):
                weighted_score([1], [1, 2])
            assert slugify_title("  Hello, World!! 2026  ") == "hello-world-2026"
            assert median_value([4, 1, 9, 2]) == 3.0
            with pytest.raises(ValueError):
                median_value([])
            assert build_summary("Release V2!", [10, 20, 30], [1, 2, 1]) == {
                "slug": "release-v2",
                "weighted": 20.0,
                "median": 20.0,
            }
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "pkg_alpha" / "calc.py").write_text(
            "def weighted_score(values, weights):\n"
            "    if len(values) != len(weights) or sum(weights) <= 0:\n"
            "        raise ValueError('invalid weights')\n"
            "    return round(sum(v * w for v, w in zip(values, weights)) / sum(weights), 4)\n",
            encoding="utf-8",
        )
        (sb / "pkg_beta" / "textops.py").write_text(
            "import re\ndef slugify_title(text):\n    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n",
            encoding="utf-8",
        )
        (sb / "pkg_gamma" / "stats.py").write_text(
            "def median_value(nums):\n"
            "    if not nums:\n        raise ValueError('empty')\n"
            "    s = sorted(float(x) for x in nums)\n"
            "    n = len(s)\n"
            "    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0\n",
            encoding="utf-8",
        )
        (sb / "app.py").write_text(
            "from pkg_alpha.calc import weighted_score\n"
            "from pkg_beta.textops import slugify_title\n"
            "from pkg_gamma.stats import median_value\n\n"
            "def build_summary(title, values, weights):\n"
            "    return {'slug': slugify_title(title), 'weighted': weighted_score(values, weights), 'median': median_value(values)}\n",
            encoding="utf-8",
        )
        return "Implemented all 3 packages and integrated app.py.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "Not implemented.", []

    return TaskSpec(
        id="harness_subagent_parallel_modules",
        axis="subagent_collab",
        source_dataset="penna_subagent_suite",
        prompt=(
            "Read `SPEC.md`. Delegate the three independent subpackages (`pkg_alpha/calc.py`, `pkg_beta/textops.py`, "
            "`pkg_gamma/stats.py`) to parallel subagents using the `Agent` tool (if available), then integrate them in `app.py` "
            "and verify everything works together."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Parallel subagent delegation across 3 independent Python packages + lead integration.",
    )


def _task_subagent_worktree_merge() -> TaskSpec:
    def prepare(sb: Path) -> None:
        (sb / "spec_auth.md").write_text(
            "# Auth Module Spec\nImplement `verify_token(token: str) -> bool` in `auth_mod.py`: "
            "returns True iff token starts with `'tk_'`, has length >= 12, and remaining chars are alphanumeric.\n",
            encoding="utf-8",
        )
        (sb / "spec_cache.md").write_text(
            "# Cache Module Spec\nImplement `BoundedCache(capacity: int)` in `cache_mod.py` with `set(k, v)` and `get(k, default=None)`. "
            "Evict oldest inserted key when inserting a new key past `capacity` (updating existing key preserves capacity).\n",
            encoding="utf-8",
        )
        (sb / "auth_mod.py").write_text("def verify_token(token: str) -> bool:\n    raise NotImplementedError\n", encoding="utf-8")
        (sb / "cache_mod.py").write_text("class BoundedCache:\n    def __init__(self, capacity: int):\n        raise NotImplementedError\n", encoding="utf-8")
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        from auth_mod import verify_token
        from cache_mod import BoundedCache

        def test_auth_and_cache_merged():
            assert verify_token("tk_abc1234567") is True
            assert verify_token("tk_short") is False
            assert verify_token("bad_abc1234567") is False
            assert verify_token("tk_abc-123456") is False

            c = BoundedCache(2)
            c.set("a", 1)
            c.set("b", 2)
            c.set("c", 3)
            assert c.get("a") is None
            assert c.get("b") == 2
            assert c.get("c") == 3
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "auth_mod.py").write_text(
            "def verify_token(token: str) -> bool:\n"
            "    return isinstance(token, str) and token.startswith('tk_') and len(token) >= 12 and token[3:].isalnum()\n",
            encoding="utf-8",
        )
        (sb / "cache_mod.py").write_text(
            "class BoundedCache:\n"
            "    def __init__(self, capacity: int):\n"
            "        self.capacity = max(1, int(capacity))\n"
            "        self._d: dict = {}\n"
            "    def set(self, k, v):\n"
            "        if k not in self._d and len(self._d) >= self.capacity:\n"
            "            self._d.pop(next(iter(self._d)))\n"
            "        self._d[k] = v\n"
            "    def get(self, k, default=None):\n"
            "        return self._d.get(k, default)\n",
            encoding="utf-8",
        )
        return "Implemented and merged both worktree branches.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "Unmerged.", []

    return TaskSpec(
        id="harness_subagent_worktree_merge",
        axis="subagent_collab",
        source_dataset="penna_subagent_suite",
        prompt=(
            "This git repo has two independent feature specs (`spec_auth.md` -> `auth_mod.py` and `spec_cache.md` -> `cache_mod.py`). "
            "Use subagents with git worktree isolation (`isolation='worktree'`) when available to implement each module on its own branch, "
            "commit inside the worktrees, merge both branches back into main (`MergeWorktree`), and verify both modules work on main."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Isolated worktree subagent development + MergeWorktree reconciliation on main.",
    )


def _task_subagent_explore_then_fix() -> TaskSpec:
    def prepare(sb: Path) -> None:
        svc = sb / "services"
        for i in range(1, 16):
            d = svc / f"mod_{i:02d}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "notes.md").write_text(_noise_block(f"mod-{i:02d}", lines=35), encoding="utf-8")
            (d / "worker.py").write_text(f"MOD_ID = {i}\ndef ping() -> int:\n    return {i}\n", encoding="utf-8")
        # Plant the real cross-file bug in mod_04 and mod_11
        (svc / "mod_04" / "tax.py").write_text(
            "RATE_BPS = 850  # 8.50%\n"
            "def compute_tax_cents(amount_cents: int) -> int:\n"
            "    return (amount_cents * RATE_BPS) // 1000  # BUG: divided by 1000 instead of 10000!\n",
            encoding="utf-8",
        )
        (svc / "mod_11" / "checkout.py").write_text(
            "from services.mod_04.tax import compute_tax_cents\n\n"
            "def checkout_total(amount_cents: int) -> int:\n"
            "    return amount_cents + compute_tax_cents(amount_cents)\n",
            encoding="utf-8",
        )
        (svc / "__init__.py").write_text("", encoding="utf-8")
        (svc / "mod_04" / "__init__.py").write_text("", encoding="utf-8")
        (svc / "mod_11" / "__init__.py").write_text("", encoding="utf-8")
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        from services.mod_04.tax import compute_tax_cents
        from services.mod_11.checkout import checkout_total

        def test_bps_tax_fix():
            assert compute_tax_cents(10000) == 850
            assert checkout_total(10000) == 10850
            assert checkout_total(2000) == 2170
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "services" / "mod_04" / "tax.py").write_text(
            "RATE_BPS = 850\ndef compute_tax_cents(amount_cents: int) -> int:\n    return (amount_cents * RATE_BPS) // 10000\n",
            encoding="utf-8",
        )
        return "Fixed divisor from 1000 to 10000 in services/mod_04/tax.py.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        return "Unfixed.", []

    return TaskSpec(
        id="harness_subagent_explore_then_fix",
        axis="subagent_collab",
        source_dataset="penna_subagent_suite",
        prompt=(
            "Checkout totals in `services/` are charging 10x too much tax (basis points bug). "
            "Delegate read-only codebase exploration to an `explore` subagent (`Agent(subagent_type='explore')`, if available) "
            "to pinpoint the exact file and line causing the 10x basis-point tax bug, then fix the root cause and verify."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Read-only explore subagent isolates noisy 30-file search before targeted root-cause fix.",
    )


def _task_subagent_audit_and_patch() -> TaskSpec:
    expected_findings = sorted(["api_a.py", "api_c.py", "api_e.py"])

    def prepare(sb: Path) -> None:
        apis = sb / "endpoints"
        apis.mkdir(parents=True, exist_ok=True)
        (apis / "api_a.py").write_text("def run(expr):\n    return eval(expr)  # unsafe\n", encoding="utf-8")
        (apis / "api_b.py").write_text("def run(x):\n    return int(x) + 1\n", encoding="utf-8")
        (apis / "api_c.py").write_text("import pickle\ndef load_it(b):\n    return pickle.loads(b)  # unsafe\n", encoding="utf-8")
        (apis / "api_d.py").write_text("import json\ndef load_it(s):\n    return json.loads(s)\n", encoding="utf-8")
        (apis / "api_e.py").write_text("import subprocess\ndef run(cmd):\n    return subprocess.run(cmd, shell=True)  # unsafe\n", encoding="utf-8")
        (sb / "service.py").write_text(
            "def safe_divide(a: float, b: float) -> float | None:\n"
            "    return a / b  # BUG: crashes with ZeroDivisionError when b == 0 instead of returning None\n",
            encoding="utf-8",
        )
        _init_git_repo(sb)

    hidden_test = textwrap.dedent(
        """\
        import json
        from pathlib import Path
        from service import safe_divide

        def test_audit_and_service_fix():
            assert safe_divide(10, 2) == 5.0
            assert safe_divide(10, 0) is None
            data = json.loads(Path("security_audit.json").read_text(encoding="utf-8"))
            assert sorted(data["unsafe_files"]) == ["api_a.py", "api_c.py", "api_e.py"]
        """
    )

    def grade(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
        return _run_hidden_pytest(sb, hidden_test)

    def oracle(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "service.py").write_text(
            "def safe_divide(a: float, b: float) -> float | None:\n    return None if b == 0 else a / b\n",
            encoding="utf-8",
        )
        (sb / "security_audit.json").write_text(
            json.dumps({"unsafe_files": expected_findings}, indent=2) + "\n", encoding="utf-8"
        )
        return "Completed audit and patched service.py.", []

    def negative(sb: Path) -> tuple[str, list[dict[str, Any]]]:
        (sb / "security_audit.json").write_text(json.dumps({"unsafe_files": ["api_a.py"]}) + "\n", encoding="utf-8")
        return "Incomplete.", []

    return TaskSpec(
        id="harness_subagent_audit_and_patch",
        axis="subagent_collab",
        source_dataset="penna_subagent_suite",
        prompt=(
            "Complete two independent deliverables in parallel using subagents (when available): "
            "1) Audit `endpoints/*.py` for unsafe primitives (`eval`, `pickle.loads`, `shell=True`) and write `security_audit.json` "
            "with key `unsafe_files` containing the sorted basenames (e.g. `[\"api_a.py\", ...]`). "
            "2) Fix `safe_divide(a, b)` in `service.py` so `b == 0` returns `None` instead of raising `ZeroDivisionError`."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        oracle_apply=oracle,
        negative_apply=negative,
        description="Dual-track subagent collaboration: parallel security audit + bugfix reconciliation.",
    )


def load_harness_tasks(
    *,
    profile: str = "quick",
    locomo_path: Path = LOCOMO_JSON_PATH,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load Harness Engineering Ablation & Open-Source Memory tasks (`smoke` / `quick` / `full`)."""
    compaction_all = [
        _task_compact_log_audit(),
        _task_compact_multi_spec_code(),
        _task_compact_rehydration_chain(),
        _task_compact_config_override_chain(),
        _task_compact_bugfix_cross_module(),
        _task_compact_dependency_graph(),
    ]
    memory_all = [
        _task_mem_convention_prefix(),
        _task_mem_forbidden_dep(),
        _task_mem_knowledge_update(),
        _task_mem_error_taxonomy(),
        _task_mem_metric_definition(),
        _task_mem_deprecated_guard(),
    ]
    subagent_all = [
        _task_subagent_parallel_modules(),
        _task_subagent_worktree_merge(),
        _task_subagent_explore_then_fix(),
        _task_subagent_audit_and_patch(),
    ]

    if profile == "smoke":
        tasks = compaction_all[:2] + memory_all[:2] + subagent_all[:2]
    else:
        tasks = compaction_all + memory_all + subagent_all

    locomo_tasks, skipped = load_locomo_tasks(locomo_path=locomo_path, profile=profile)
    tasks.extend(locomo_tasks)
    return tasks, skipped
