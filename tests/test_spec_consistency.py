"""Automated consistency verifier for Penna's domain glossary and slim ADRs.

Checks GLOSSARY purity, file and symbol references against src/penna/,
sequential ADR numbering and slim-format hygiene, and bold glossary references
across docs/adr/.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GLOSSARY = ROOT / "GLOSSARY.md"
ADR_DIR = ROOT / "docs" / "adr"
TUI_SPEC = ROOT / "docs" / "tui-interaction-spec.md"

_ADR_FILES = (
    tuple(sorted(p for p in ADR_DIR.glob("*.md") if not p.name.startswith("README")))
    if ADR_DIR.is_dir()
    else ()
)
_SKIP_NO_ADRS = pytest.mark.skipif(
    not _ADR_FILES,
    reason="docs/adr/ is gitignored and absent in tracked-only checkouts",
)

_ADR_FILENAME_RX = re.compile(r"^(\d{4})-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")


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


def _matches_glossary(ref: str, canonical_folded: dict[str, str]) -> bool:
    fold = ref.casefold()
    if fold in canonical_folded:
        return True
    if fold.endswith("s") and fold[:-1] in canonical_folded:
        return True
    if fold.endswith("ies") and (fold[:-3] + "y") in canonical_folded:
        return True
    return False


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
            assert _matches_glossary(ref, canonical_folded), (
                f"Undefined bold glossary reference **{ref}** inside {term!r}"
            )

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


def test_existing_code_symbols_match_source() -> None:
    checks = [
        ("src/penna/model/pool.py", "VALID_ROLES"),
        ("src/penna/model/pool.py", "shares_server"),
        ("src/penna/runtime/agent/defs.py", "NAME_RX"),
        ("src/penna/runtime/agent/defs.py", "BUILTIN_NAMES"),
        ("src/penna/context/skills/install.py", "_NAME_RX"),
        ("src/penna/context/project.py", "_SKILL_SOURCE_PRIORITY"),
        ("src/penna/context/memory/wal.py", "MAX_TRANSCRIPT_CHARS"),
        ("src/penna/context/memory/extract.py", "MAX_EXISTING_BODY_CHARS"),
        ("src/penna/context/memory/extract.py", "MAX_CONSOLIDATION_CHARS"),
        ("src/penna/model/scheduler.py", "class EndpointScheduler"),
        ("src/penna/context/precompute.py", "class Sidecar"),
        ("src/penna/context/precompute.py", "def run_shards("),
        ("src/penna/context/session.py", "def repair("),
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
def test_adr_sequential_numbering_and_slim_format() -> None:
    numbers: list[int] = []
    for adr in _ADR_FILES:
        m = _ADR_FILENAME_RX.match(adr.name)
        assert m is not None, f"Invalid ADR filename format: {adr.name}"
        numbers.append(int(m.group(1)))

        text = _read(adr)
        assert text.startswith("# "), f"{adr.name} must start with a level-1 title heading"
        assert "—" not in text, f"Em dash found in {adr.name}"
        assert "Status: Proposed" not in text, f"Stale Proposed status in {adr.name}"
        assert "## Verification and acceptance criteria" not in text, (
            f"Spec checklist bloat found in {adr.name}"
        )

    assert numbers == list(range(1, len(numbers) + 1)), (
        f"ADRs must be numbered sequentially from 0001 with no gaps; found {numbers}"
    )


@_SKIP_NO_ADRS
def test_adr_paths_and_glossary_terms() -> None:
    terms = _glossary_terms(_read(GLOSSARY))
    canonical_folded = {t.casefold(): t for t in terms}
    path_rx = re.compile(r"`((?:src/penna|docs/adr)/[A-Za-z0-9_./-]+\.(?:py|md))`")

    for adr in _ADR_FILES:
        text = _read(adr)
        for m in path_rx.finditer(text):
            rel = m.group(1)
            assert (ROOT / rel).exists(), f"{adr.name} references non-existent path: {rel}"
        for ref in re.findall(r"\*\*([^*]+)\*\*", text):
            assert _matches_glossary(ref, canonical_folded), (
                f"Undefined bold glossary reference **{ref}** in {adr.name}"
            )


def test_tui_spec_hygiene_when_present() -> None:
    if not TUI_SPEC.exists():
        pytest.skip("docs/tui-interaction-spec.md is absent")
    tui = _read(TUI_SPEC)
    pre_sec9 = tui.split("## 9.", 1)[0]
    assert "_held" not in pre_sec9, "Private symbol _held leaked into user-facing TUI prose (§§1-8)"
    assert "SteerInput" not in pre_sec9, "Private symbol SteerInput leaked into user-facing TUI prose (§§1-8)"
    assert "Penna 不使用 SQLite" in tui
    assert "—" not in tui, "Em dash found in docs/tui-interaction-spec.md"
