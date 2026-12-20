"""Automated consistency verifier for Penna's core specification documents.

Checks GLOSSARY purity, file and symbol references against src/penna/, honest
Implemented vs Proposed status markers, bidirectional ADR cross-references,
TUI spec hygiene, and presence of falsifiable acceptance criteria.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GLOSSARY = ROOT / "GLOSSARY.md"
ADR_DIR = ROOT / "docs" / "adr"
TUI_SPEC = ROOT / "docs" / "tui-interaction-spec.md"

ADR_0007 = ADR_DIR / "0007-background-memory-extraction-and-scope-boundary.md"
ADR_0009 = ADR_DIR / "0009-unix-tui-panel-interaction-contract.md"
ADR_0011 = ADR_DIR / "0011-builtin-subagents-depth-and-slot-aware-dispatch.md"
ADR_0013 = ADR_DIR / "0013-global-declarative-plugin-packs.md"
ADR_0014 = ADR_DIR / "0014-unified-tier1-tier2-slot-aware-dispatch.md"

_REQUIRED_ADRS = (ADR_0007, ADR_0009, ADR_0011, ADR_0013, ADR_0014)
_ADRS_PRESENT = all(p.exists() for p in _REQUIRED_ADRS)
_SKIP_NO_ADRS = pytest.mark.skipif(
    not _ADRS_PRESENT,
    reason="docs/adr/ is gitignored and absent in tracked-only checkouts",
)

REVISED_SPECS = tuple(p for p in (GLOSSARY, ADR_0009, ADR_0013, ADR_0014, TUI_SPEC) if p.exists())


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _glossary_terms(text: str) -> dict[str, tuple[str, list[str]]]:
    """Return {term: (definition, avoid_items)} parsed from GLOSSARY.md."""
    pattern = re.compile(
        r"^\*\*([^*]+)\*\*:\s*\n(.+?)\n_Avoid_:\s*(.+)$",
        re.MULTILINE,
    )
    out: dict[str, tuple[str, list[str]]] = {}
    for m in pattern.finditer(text):
        term = m.group(1).strip()
        defn = m.group(2).strip()
        avoids = [a.strip() for a in m.group(3).split(",") if a.strip()]
        out[term] = (defn, avoids)
    return out


def test_glossary_domain_purity_and_boundaries() -> None:
    text = _read(GLOSSARY)
    terms = _glossary_terms(text)

    required = {
        "Model Node",
        "Role Route",
        "Model Tier",
        "Health Probe",
        "Task",
        "Subagent",
        "Foreground Subagent",
        "Background Subagent",
        "Named Agent",
        "Background Shell Job",
        "Background Activity",
        "Skill",
        "Skill Source",
        "Plugin Pack",
        "Turn Queue",
        "Memory Extraction",
    }
    missing = required - set(terms)
    assert not missing, f"Missing glossary terms: {sorted(missing)}"

    # No leaked config keys, syntax delimiters, or em dashes in pure domain language
    forbidden_tokens = (
        "`tier1`",
        "`tier2`",
        "`primary`",
        "`fast`",
        "`low`",
        "<Prefix>:<name>",
        "`pluginPaths`",
        "`llm_judges_enabled`",
        "`_held`",
        "`SteerInput`",
        "—",
    )
    for tok in forbidden_tokens:
        assert tok not in text, f"Leaked implementation token or em-dash in GLOSSARY.md: {tok!r}"

    # New and revised domain clusters must never collide with another canonical term or share ambiguous avoid labels
    canonical_folded = {t.casefold(): t for t in terms}
    deliberate_contrast_pairs = {
        ("Conversation History", "Input History"),
        ("Input History", "Conversation History"),
    }
    for term, (defn, avoids) in terms.items():
        for av in avoids:
            hit = canonical_folded.get(av.casefold())
            assert hit is None or hit == term or (term, hit) in deliberate_contrast_pairs, (
                f"Term {term!r} lists canonical term {hit!r} under _Avoid_"
            )
        # Every bold cross-reference inside a definition must match a defined term (or simple plural)
        for ref in re.findall(r"\*\*([^*]+)\*\*", defn):
            ref_fold = ref.casefold()
            valid = (
                ref_fold in canonical_folded
                or (ref_fold.endswith("s") and ref_fold[:-1] in canonical_folded)
            )
            assert valid, f"Undefined bold glossary reference **{ref}** inside {term!r}"

    # Verify zero duplicate _Avoid_ labels across execution/monitoring and plugin/skill clusters
    checked_cluster = (
        "Task",
        "Subagent",
        "Background Subagent",
        "Background Shell Job",
        "Background Activity",
        "Skill Source",
        "Plugin Pack",
        "Named Agent",
        "Model Tier",
        "Role Route",
    )
    seen_avoid: dict[str, str] = {}
    allowed_shared = {"runtime plugin", "shell job", "background job"}
    for term in checked_cluster:
        for av in terms[term][1]:
            key = av.casefold()
            if key in allowed_shared:
                continue
            assert key not in seen_avoid, (
                f"Duplicate _Avoid_ label {av!r} shared by {seen_avoid[key]!r} and {term!r}"
            )
            seen_avoid[key] = term


@_SKIP_NO_ADRS
def test_spec_file_paths_exist() -> None:
    path_rx = re.compile(r"`((?:src/penna|docs/adr)/[A-Za-z0-9_./-]+\.(?:py|md))`")
    specs = [ADR_0007, ADR_0009, ADR_0011, ADR_0013, ADR_0014]
    if TUI_SPEC.exists():
        specs.append(TUI_SPEC)
    for spec in specs:
        text = _read(spec)
        for m in path_rx.finditer(text):
            rel = m.group(1)
            trailing = text[m.end():m.end() + 12]
            if "新增" in trailing or "(new)" in trailing:
                continue
            assert (ROOT / rel).exists(), f"{spec.name} references non-existent path: {rel}"


def test_existing_code_symbols_match_source() -> None:
    checks = [
        ("src/penna/model/pool.py", "VALID_ROLES"),
        ("src/penna/model/pool.py", "shares_server"),
        ("src/penna/runtime/agent/defs.py", "NAME_RX"),
        ("src/penna/runtime/agent/defs.py", "BUILTIN_NAMES"),
        ("src/penna/context/skills/install.py", "_NAME_RX"),
        ("src/penna/context/project.py", "_SKILL_SOURCE_PRIORITY"),
        ("src/penna/context/memory/extract.py", "MAX_TRANSCRIPT_CHARS"),
        ("src/penna/context/memory/extract.py", "MAX_EXISTING_BODY_CHARS"),
        ("src/penna/context/memory/extract.py", "MAX_CONSOLIDATION_CHARS"),
        ("src/penna/context/precompute.py", "class Sidecar"),
        ("src/penna/context/precompute.py", "def run_shards("),
        ("src/penna/context/session.py", "def repair("),
        ("src/penna/context/session.py", "_read_complete_lines"),
        ("src/penna/cli/panels/panel.py", "class SettingsPanel"),
        ("src/penna/cli/panels/model.py", "class NodeForm"),
        ("src/penna/cli/pager.py", "class PagerPanel"),
        ("src/penna/utils/shell.py", "class ProcessTree"),
        ("src/penna/utils/shell.py", "_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE"),
    ]
    for rel, symbol in checks:
        src = _read(ROOT / rel)
        assert symbol in src, f"Expected symbol {symbol!r} not found in {rel}"


@_SKIP_NO_ADRS
def test_adr_status_honesty() -> None:
    adr0009 = _read(ADR_0009)
    if (ROOT / "src/penna/cli/model_manager.py").exists():
        assert "2026-12-14 amendment Proposed" in adr0009
    else:
        assert "Status: Implemented" in adr0009
        assert "2026-12-14 amendment" in adr0009

    adr0013 = _read(ADR_0013)
    if (ROOT / "src/penna/context/plugins/__init__.py").exists() and (ROOT / "src/penna/cli/panels/plugins.py").exists():
        assert "Status: Implemented" in adr0013
    else:
        assert "Status: Proposed" in adr0013

    adr0014 = _read(ADR_0014)
    if '"tier1"' in _read(ROOT / "src/penna/model/pool.py") and "dispatch_auxiliary" in _read(ROOT / "src/penna/model/pool.py"):
        assert "Status: Implemented" in adr0014
    else:
        assert "Status: Proposed" in adr0014

    if TUI_SPEC.exists():
        tui = _read(TUI_SPEC)
        assert "### 9.1 已實作基準" in tui
        assert "### 9.2 2026-12-14 擴充修訂" in tui


@_SKIP_NO_ADRS
def test_bidirectional_adr_cross_references() -> None:
    adr0007 = _read(ADR_0007)
    adr0009 = _read(ADR_0009)
    adr0011 = _read(ADR_0011)
    adr0013 = _read(ADR_0013)
    adr0014 = _read(ADR_0014)

    # Bidirectional 0007 <-> 0014
    assert "ADR 0014" in adr0007
    assert "ADR 0007" in adr0014

    # Bidirectional 0011 <-> 0013 and 0011 <-> 0014
    assert "ADR 0013" in adr0011 and "ADR 0014" in adr0011
    assert "ADR 0011" in adr0013
    assert "ADR 0011" in adr0014

    # ADR 0005 fail-closed preserved across 0009, 0013, 0014
    for doc in (adr0009, adr0013, adr0014):
        assert "ADR 0005" in doc
    assert "auto-enables user-scope `llm_judges_enabled`" not in adr0009

    # TUI spec references glossary and all relevant ADRs when present
    if TUI_SPEC.exists():
        tui = _read(TUI_SPEC)
        for target in (
            "GLOSSARY.md",
            "0005-",
            "0007-",
            "0009-",
            "0010-",
            "0011-",
            "0012-",
            "0013-",
            "0014-",
        ):
            assert target in tui, f"docs/tui-interaction-spec.md missing reference to {target}"


def test_tui_spec_hygiene_acceptance_and_no_em_dash() -> None:
    if not TUI_SPEC.exists() and not _ADRS_PRESENT:
        pytest.skip("docs/adr/ and docs/tui-interaction-spec.md are absent in tracked-only checkouts")
    if TUI_SPEC.exists():
        tui = _read(TUI_SPEC)
        pre_sec9 = tui.split("## 9.", 1)[0]
        assert "_held" not in pre_sec9, "Private symbol _held leaked into user-facing TUI prose (§§1-8)"
        assert "SteerInput" not in pre_sec9, "Private symbol SteerInput leaked into user-facing TUI prose (§§1-8)"
        assert "Penna 不使用 SQLite" in tui

    if _ADRS_PRESENT:
        for adr in (ADR_0009, ADR_0013, ADR_0014):
            text = _read(adr)
            assert "## Verification and acceptance criteria" in text, f"{adr.name} missing acceptance criteria section"
            assert "tests/test_" in text, f"{adr.name} missing concrete pytest suite references"

    for spec in REVISED_SPECS:
        assert "—" not in _read(spec), f"Em dash found in {spec.name}"
