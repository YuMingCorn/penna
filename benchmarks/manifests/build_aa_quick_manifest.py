"""Build the deterministic 60-task stratified Quick Profile manifest for the AA Public Track.

Reads downloaded JSONL datasets from benchmarks/.cache/aa/ and writes
benchmarks/manifests/aa_quick_v1.json using random.Random(42) over sorted strata
so external reviewers can verify zero cherry-picking and exact reproducibility.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

MANIFEST_VERSION = "aa_quick_v2"
SEED = 42
EXCLUDED_KNOWN_BAD_IFBENCH_KEYS: tuple[str, ...] = ("212",)
EXCLUDED_KNOWN_BAD_IDS: tuple[str, ...] = ("aa_ifbench_212",)
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_ROOT = REPO_ROOT / "benchmarks" / ".cache" / "aa"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / f"{MANIFEST_VERSION}.json"

# Explicit mapping for all 65 problems in SciCode1/SciCode problems_test.jsonl.
# The raw JSONL omits a discipline/domain field, so the classification is encoded
# explicitly here for full auditability.
SCICODE_DOMAIN_BY_ID: dict[str, str] = {
    # physics_quantum
    "11": "physics_quantum",  # GADC_entanglement
    "15": "physics_quantum",  # Crank_Nicolson_for_time_dependent_Schrodinger
    "40": "physics_quantum",  # Spliting_Operator
    "52": "physics_quantum",  # Shooting_algo_H_atom
    "57": "physics_quantum",  # 1D_harmonic_oscillator_numerov_shooting
    "58": "physics_quantum",  # Tolman_Oppenheimer_Volkoff_star
    "59": "physics_quantum",  # VQE
    "62": "physics_quantum",  # dmrg
    "65": "physics_quantum",  # GHZ_protocol_fidelity
    "71": "physics_quantum",  # GADC_rev_coherent_info
    # physics_optics_em
    "2": "physics_optics_em",   # Gaussian_Beam_Focus
    "8": "physics_optics_em",   # Spatial_filters_III
    "13": "physics_optics_em",  # Maxwell_Equation_Solver
    "14": "physics_optics_em",  # Brownian_motion_in_the_optical_tweezer
    "22": "physics_optics_em",  # Beam_translation_reexpansion
    "27": "physics_optics_em",  # Design_trade_offs_for_high_speed_photodetectors
    "28": "physics_optics_em",  # Gaussian_Beam_Intensity
    "32": "physics_optics_em",  # Multiparticle_dynamics_in_the_optical_tweezer_array
    "37": "physics_optics_em",  # ray_optics_spherical_aberration
    "39": "physics_optics_em",  # Reflection_spectra_for_a_Distributed_Bragg_Reflector
    "42": "physics_optics_em",  # The_threshold_current_for_multi_quantum_well_lasers
    "43": "physics_optics_em",  # two_end_fiber_laser_generator
    "48": "physics_optics_em",  # MEELS_conversion
    "61": "physics_optics_em",  # Xray_conversion_I
    "73": "physics_optics_em",  # Xray_conversion_II
    # materials_condensed
    "12": "materials_condensed",  # Schrodinger_DFT_with_SCF
    "17": "materials_condensed",  # linear_tetrahedron_method
    "20": "materials_condensed",  # phonon_angular_momentum
    "21": "materials_condensed",  # Absorption_coefficient_for_alloy_GaAlAs
    "33": "materials_condensed",  # phase_diagram_chern_haldane_model_v1
    "34": "materials_condensed",  # PN_diode_band_diagram
    "35": "materials_condensed",  # Quantum_Dot_Absorption_Spectrum
    "36": "materials_condensed",  # Quasi_Fermi_levels_of_photo_resistor_out_of_equilibrium
    "50": "materials_condensed",  # Replica_symmetry_breaking
    "66": "materials_condensed",  # kolmogorov_crespi_potential
    "67": "materials_condensed",  # LEG_Dyson_equation_bulk
    "69": "materials_condensed",  # LEG_Dyson_equation_semi_infinite
    "72": "materials_condensed",  # ising_model
    "75": "materials_condensed",  # graphene_tight_binding
    # chemistry_md
    "30": "chemistry_md",  # helium_slater_jastrow_wavefunction
    "46": "chemistry_md",  # helium_atom_vmc
    "60": "chemistry_md",  # Widom_particle_insertion
    "64": "chemistry_md",  # GCMC
    "68": "chemistry_md",  # helium_atom_dmc
    "77": "chemistry_md",  # Berendsen_thermostat
    "79": "chemistry_md",  # Nose_Hoover_chain_thermostat
    "80": "chemistry_md",  # Anderson_thermostat
    # biology_ecology
    "25": "biology_ecology",  # CRM_in_chemostat
    "26": "biology_ecology",  # CRM_in_serial_dilution
    "41": "biology_ecology",  # Structural_stability_in_serial_dilution
    "53": "biology_ecology",  # Stochastic_Lotka_Volterra
    "56": "biology_ecology",  # temporal_niches
    "76": "biology_ecology",  # protein_dna_binding
    # math_numerical
    "5": "math_numerical",   # Lanczos
    "9": "math_numerical",   # Weighted_Jacobi
    "16": "math_numerical",  # Davidson_method
    "18": "math_numerical",  # NURBS
    "23": "math_numerical",  # Blahut_Arimoto
    "24": "math_numerical",  # Burgers_equation
    "31": "math_numerical",  # independent_component_analysis
    "45": "math_numerical",  # finite_difference_heat_equation
    "54": "math_numerical",  # SUPG
    "55": "math_numerical",  # Swift_Hohenberg
    "63": "math_numerical",  # Estimating_Stock_Option_Price
    "74": "math_numerical",  # Householder_QR
}

SCICODE_DOMAINS = (
    "biology_ecology",
    "chemistry_md",
    "materials_condensed",
    "math_numerical",
    "physics_optics_em",
    "physics_quantum",
)

IFBENCH_PREFIX_ORDER = (
    "repeat",
    "custom",
    "sentence",
    "ratio",
    "count",
    "words",
    "format",
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing dataset file {path}. Run: uv run python benchmarks/fetch_datasets.py --track aa"
        )
    return [json.loads(ln) for ln in path.read_text("utf-8").splitlines() if ln.strip()]


def _sample_livecodebench(cache_root: Path, rng: random.Random) -> dict[str, Any]:
    path = cache_root / "livecodebench" / "test6.jsonl"
    rows = _read_jsonl(path)
    by_diff: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        diff = str(row["difficulty"]).strip().lower()
        by_diff[diff].append(row)
    quotas = [("easy", 4), ("medium", 8), ("hard", 4)]
    selected: list[dict[str, Any]] = []
    for diff, count in quotas:
        pool = sorted(by_diff[diff], key=lambda r: str(r["question_id"]))
        if len(pool) < count:
            raise ValueError(f"livecodebench_v6 stratum {diff!r} has {len(pool)} < {count} items")
        for row in rng.sample(pool, count):
            selected.append(
                {
                    "task_id": str(row["question_id"]),
                    "stratum": diff,
                    "difficulty": diff,
                    "platform": str(row.get("platform", "")),
                    "contest_date": str(row.get("contest_date", "")),
                    "question_title": str(row.get("question_title", "")),
                }
            )
    return {
        "source_file": "benchmarks/.cache/aa/livecodebench/test6.jsonl",
        "pool_size": len(rows),
        "stratum_counts": {k: len(by_diff[k]) for k in sorted(by_diff)},
        "target_quotas": dict(quotas),
        "selected": selected,
    }


def _sample_scicode(cache_root: Path, rng: random.Random) -> dict[str, Any]:
    path = cache_root / "scicode" / "problems_test.jsonl"
    rows = _read_jsonl(path)
    by_domain: dict[str, list[dict[str, Any]]] = defaultdict(list)
    missing_ids: list[str] = []
    for row in rows:
        pid = str(row["problem_id"])
        domain = SCICODE_DOMAIN_BY_ID.get(pid)
        if not domain:
            missing_ids.append(pid)
            continue
        by_domain[domain].append(row)
    if missing_ids:
        raise ValueError(f"Unclassified SciCode problem_ids: {missing_ids}")
    selected: list[dict[str, Any]] = []
    for domain in SCICODE_DOMAINS:
        pool = sorted(by_domain[domain], key=lambda r: int(r["problem_id"]))
        if len(pool) < 2:
            raise ValueError(f"SciCode domain {domain!r} has {len(pool)} < 2 items")
        for row in rng.sample(pool, 2):
            selected.append(
                {
                    "task_id": str(row["problem_id"]),
                    "stratum": domain,
                    "domain": domain,
                    "problem_name": str(row.get("problem_name", "")),
                    "num_sub_steps": len(row.get("sub_steps") or []),
                }
            )
    return {
        "source_file": "benchmarks/.cache/aa/scicode/problems_test.jsonl",
        "pool_size": len(rows),
        "stratum_counts": {k: len(by_domain[k]) for k in SCICODE_DOMAINS},
        "target_quotas": {k: 2 for k in SCICODE_DOMAINS},
        "selected": selected,
    }


def _aime_stratum(idx: int) -> str:
    """Stratify by position within each 15-problem AIME exam (I: 0-14, II: 15-29)."""
    pos = idx % 15
    if pos < 5:
        return "early"
    if pos < 10:
        return "mid"
    return "late"


def _sample_aime25(cache_root: Path, rng: random.Random) -> dict[str, Any]:
    path = cache_root / "aime25" / "test.jsonl"
    rows = _read_jsonl(path)
    by_band: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        idx = int(row["id"])
        by_band[_aime_stratum(idx)].append(row)
    quotas = [("early", 6), ("mid", 4), ("late", 6)]
    selected: list[dict[str, Any]] = []
    for band, count in quotas:
        pool = sorted(by_band[band], key=lambda r: int(r["id"]))
        if len(pool) < count:
            raise ValueError(f"aime25 stratum {band!r} has {len(pool)} < {count} items")
        for row in rng.sample(pool, count):
            idx = int(row["id"])
            selected.append(
                {
                    "task_id": str(row["id"]),
                    "stratum": band,
                    "exam": "AIME_2025_I" if idx < 15 else "AIME_2025_II",
                    "exam_problem_num": (idx % 15) + 1,
                }
            )
    return {
        "source_file": "benchmarks/.cache/aa/aime25/test.jsonl",
        "pool_size": len(rows),
        "stratum_counts": {k: len(by_band[k]) for k in ("early", "mid", "late")},
        "target_quotas": dict(quotas),
        "selected": selected,
    }


def _sample_ifbench(
    cache_root: Path,
    rng: random.Random,
    *,
    exclude_keys: frozenset[str] = frozenset(EXCLUDED_KNOWN_BAD_IFBENCH_KEYS),
) -> dict[str, Any]:
    path = cache_root / "ifbench" / "IFBench_test.jsonl"
    raw_rows = _read_jsonl(path)
    rows = [r for r in raw_rows if str(r.get("key")) not in exclude_keys]
    by_prefix: dict[str, list[dict[str, Any]]] = defaultdict(list)
    prefix_counts: Counter[str] = Counter()
    multi_pool: list[dict[str, Any]] = []
    for row in rows:
        inst_ids = [str(x) for x in (row.get("instruction_id_list") or [])]
        prefixes = sorted({iid.split(":", 1)[0] for iid in inst_ids})
        for p in prefixes:
            by_prefix[p].append(row)
        for iid in inst_ids:
            prefix_counts[iid.split(":", 1)[0]] += 1
        if len(inst_ids) > 1:
            multi_pool.append(row)

    selected: list[dict[str, Any]] = []
    used_keys: set[str] = set()
    for prefix in IFBENCH_PREFIX_ORDER:
        pool = sorted(
            (r for r in by_prefix[prefix] if str(r["key"]) not in used_keys),
            key=lambda r: int(r["key"]),
        )
        if len(pool) < 2:
            raise ValueError(f"ifbench stratum {prefix!r} has {len(pool)} < 2 remaining items")
        for row in rng.sample(pool, 2):
            key = str(row["key"])
            used_keys.add(key)
            selected.append(
                {
                    "task_id": key,
                    "stratum": prefix,
                    "instruction_id_list": [str(x) for x in (row.get("instruction_id_list") or [])],
                }
            )

    rem_multi = sorted(
        (r for r in multi_pool if str(r["key"]) not in used_keys),
        key=lambda r: int(r["key"]),
    )
    if len(rem_multi) < 2:
        raise ValueError(f"ifbench multi_constraint stratum has {len(rem_multi)} < 2 remaining items")
    for multi_row in rng.sample(rem_multi, 2):
        selected.append(
            {
                "task_id": str(multi_row["key"]),
                "stratum": "multi_constraint",
                "instruction_id_list": [str(x) for x in (multi_row.get("instruction_id_list") or [])],
            }
        )

    stratum_counts = {k: len(by_prefix[k]) for k in IFBENCH_PREFIX_ORDER}
    stratum_counts["multi_constraint"] = len(multi_pool)
    return {
        "source_file": "benchmarks/.cache/aa/ifbench/IFBench_test.jsonl",
        "pool_size": len(rows),
        "instruction_occurrence_counts": dict(sorted(prefix_counts.items())),
        "stratum_counts": stratum_counts,
        "target_quotas": {**{k: 2 for k in IFBENCH_PREFIX_ORDER}, "multi_constraint": 2},
        "selected": selected,
    }


def build_manifest(
    cache_root: Path = DEFAULT_CACHE_ROOT,
    *,
    seed: int = SEED,
    version: str = "v2",
) -> dict[str, Any]:
    norm = version.strip().lower()
    if norm in ("v2", "aa_quick_v2"):
        manifest_ver = "aa_quick_v2"
        exclude_if_keys = frozenset(EXCLUDED_KNOWN_BAD_IFBENCH_KEYS)
        excluded_ids = list(EXCLUDED_KNOWN_BAD_IDS)
    elif norm in ("v1", "aa_quick_v1"):
        manifest_ver = "aa_quick_v1"
        exclude_if_keys = frozenset()
        excluded_ids = []
    else:
        raise ValueError(f"Unsupported manifest version: {version!r} (expected 'v1' or 'v2')")

    rng = random.Random(seed)
    datasets = {
        "livecodebench_v6": _sample_livecodebench(cache_root, rng),
        "scicode": _sample_scicode(cache_root, rng),
        "aime25": _sample_aime25(cache_root, rng),
        "ifbench": _sample_ifbench(cache_root, rng, exclude_keys=exclude_if_keys),
    }
    counts = {name: len(block["selected"]) for name, block in datasets.items()}
    manifest: dict[str, Any] = {
        "version": manifest_ver,
        "manifest_version": manifest_ver,
        "seed": seed,
        "total_tasks": sum(counts.values()),
        "counts": counts,
        "excluded_known_bad_ids": excluded_ids,
        "sampling_rule": (
            "Deterministic stratified sampling via random.Random(42) after sorting each stratum by canonical ID. "
            "livecodebench_v6: 4 easy, 8 medium, 4 hard (16). "
            "scicode: 2 problems from each of 6 explicitly mapped scientific domains (12). "
            "aime25: 6 early (pos 0-4), 4 mid (pos 5-9), 6 late (pos 10-14) mod 15 across AIME I & II (16). "
            "ifbench: 2 tasks from each of 7 instruction constraint prefixes (rarest-first, deduplicated, "
            "excluding known-unsatisfiable IDs in v2) plus 2 multi-constraint tasks (16)."
        ),
        "datasets": datasets,
    }
    return manifest


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate deterministic AA Quick Profile manifest.")
    parser.add_argument("--cache-root", type=Path, default=DEFAULT_CACHE_ROOT)
    parser.add_argument("--version", choices=("v1", "v2"), default="v2")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--seed", type=int, default=SEED)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    manifest = build_manifest(args.cache_root, seed=args.seed, version=args.version)
    output_path = args.output or (Path(__file__).resolve().parent / f"{manifest['version']}.json")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    output_path.write_text(rendered, encoding="utf-8", newline="\n")
    print(f"Wrote {output_path} ({manifest['total_tasks']} tasks: {manifest['counts']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
