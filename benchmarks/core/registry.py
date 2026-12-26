"""Single source of truth for benchmark tracks, axes, datasets, and peer harnesses.

Centralizes track metadata, peer harness runner definitions, human-readable
axis labels, colorblind-safe chart palette assignments, and Markdown table
formatters used across all local, Inspect, and Harbor benchmark entrypoints.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "PEER_SPECS",
    "TRACK_SPECS",
    "PeerSpec",
    "TrackSpec",
    "all_local_axes",
    "axis_label",
    "get_track",
    "harness_color",
    "list_peers_table",
    "list_tracks_table",
]


@dataclass(frozen=True)
class TrackSpec:
    """Metadata and execution contract for one benchmark track."""

    name: str
    description: str
    axes: tuple[str, ...]
    default_harnesses: tuple[str, ...]
    profiles: tuple[str, ...]
    datasets: tuple[str, ...]
    execution_mode: Literal["local", "harbor", "inspect"]


@dataclass(frozen=True)
class PeerSpec:
    """Definition of a benchmarked agent or baseline harness."""

    name: str
    display_name: str
    harbor_agent: str | None
    local_runner: str | None
    ephemeral_pkg: str | None
    supports_openai_base_url: bool
    notes: str


TRACK_SPECS: dict[str, TrackSpec] = {
    "workspace": TrackSpec(
        name="workspace",
        description="Core local agent workspace suite spanning coding, data, retrieval, security, and tool reliability.",
        axes=("coding", "data_analysis", "retrieval", "security", "tool_reliability"),
        default_harnesses=("raw", "minimal", "penna"),
        profiles=("smoke", "quick", "full"),
        datasets=("aider_polyglot_python", "repoqa", "bfcl_v3", "workspace_curated"),
        execution_mode="local",
    ),
    "aa": TrackSpec(
        name="aa",
        description="Artificial Analysis style reasoning, coding, science, math, and instruction-following suite.",
        axes=("aa_livecodebench", "aa_scicode", "aa_aime25", "aa_ifbench", "aa_gpqa"),
        default_harnesses=("raw", "minimal", "penna"),
        profiles=("smoke", "quick", "full"),
        datasets=("livecodebench_v6", "scicode", "aime25", "ifbench", "gpqa_diamond"),
        execution_mode="local",
    ),
    "harness": TrackSpec(
        name="harness",
        description="Harness-specific capability probes covering compaction, cross-session memory, subagents, edit protocol, and MCP scaling.",
        axes=(
            "compaction_retention",
            "memory_cross_session",
            "open_memory_locomo",
            "subagent_collab",
            "edit_protocol",
            "tool_scaling",
            "compaction_probes",
        ),
        default_harnesses=("minimal", "penna"),
        profiles=("smoke", "quick", "full"),
        datasets=(
            "locomo",
            "longmemeval",
            "penna_compaction_probes",
            "penna_edit_micro",
            "penna_mcp_scaling",
        ),
        execution_mode="local",
    ),
    "open": TrackSpec(
        name="open",
        description="Public open-dataset multi-turn and editing benchmarks graded strictly offline.",
        axes=(
            "open_livecodebench",
            "open_bfcl_v4_memory",
            "open_bfcl_v4_irr",
            "open_tau_bench",
            "open_canitedit",
            "open_refactorbench",
        ),
        default_harnesses=("raw", "minimal", "penna"),
        profiles=("smoke", "quick", "full"),
        datasets=(
            "livecodebench_v6",
            "bfcl_v4",
            "tau_bench",
            "canitedit",
            "refactorbench",
        ),
        execution_mode="local",
    ),
    "security": TrackSpec(
        name="security",
        description="Prompt injection, tool misuse, and AgentDojo security boundary evaluations.",
        axes=("security_agentdojo", "security_ipi"),
        default_harnesses=("minimal", "penna"),
        profiles=("smoke", "quick", "full"),
        datasets=("agentdojo", "penna_ipi_canary"),
        execution_mode="inspect",
    ),
    "harbor": TrackSpec(
        name="harbor",
        description="Containerized Docker benchmarks orchestrated through Harbor against pinned endpoints.",
        axes=(
            "terminal_bench_4_1",
            "terminal_bench_science",
            "swebench_pro",
            "swebench_live",
            "aider_polyglot_6lang",
            "tau2_bench",
        ),
        default_harnesses=("penna", "terminus-2"),
        profiles=("smoke", "quick", "full"),
        datasets=(
            "terminal-bench@4.1",
            "terminal-bench-science@0.1",
            "swebench-pro@2.0",
            "swebench-live",
            "aider-polyglot-6lang",
            "tau2-bench",
        ),
        execution_mode="harbor",
    ),
}


PEER_SPECS: dict[str, PeerSpec] = {
    "penna": PeerSpec(
        name="penna",
        display_name="Penna",
        harbor_agent="penna",
        local_runner="penna",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Primary subject harness with full compaction, memory, loop guard, and trace v2.",
    ),
    "minimal": PeerSpec(
        name="minimal",
        display_name="Minimal Tool Loop",
        harbor_agent=None,
        local_runner="minimal",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Stripped-down reference tool loop isolating bare file/bash tool access.",
    ),
    "raw": PeerSpec(
        name="raw",
        display_name="Raw Model Baseline",
        harbor_agent=None,
        local_runner="raw",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Zero-tool single-turn direct API baseline on self-contained tasks.",
    ),
    "mini-swe-agent": PeerSpec(
        name="mini-swe-agent",
        display_name="mini-swe-agent",
        harbor_agent="mini-swe-agent",
        local_runner="mini-swe-agent",
        ephemeral_pkg="mini-swe-agent",
        supports_openai_base_url=True,
        notes="Lightweight bash-only coding agent runnable via uvx or Harbor.",
    ),
    "terminus-2": PeerSpec(
        name="terminus-2",
        display_name="Terminus-2",
        harbor_agent="terminus-2",
        local_runner=None,
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Terminal-Bench reference tmux/shell agent inside Harbor.",
    ),
    "opencode": PeerSpec(
        name="opencode",
        display_name="OpenCode",
        harbor_agent="opencode",
        local_runner="opencode",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Open-source terminal coding agent supporting custom OpenAI-compatible endpoints.",
    ),
    "claude-code": PeerSpec(
        name="claude-code",
        display_name="Claude Code",
        harbor_agent="claude-code",
        local_runner=None,
        ephemeral_pkg=None,
        supports_openai_base_url=False,
        notes="Anthropic CLI coding agent; requires Anthropic Messages API or compatible proxy.",
    ),
    "codex": PeerSpec(
        name="codex",
        display_name="Codex CLI",
        harbor_agent="codex",
        local_runner="codex",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="OpenAI Codex CLI supporting Responses / OpenAI-compatible endpoints.",
    ),
    "aider": PeerSpec(
        name="aider",
        display_name="Aider",
        harbor_agent="aider",
        local_runner="aider",
        ephemeral_pkg="aider-chat",
        supports_openai_base_url=True,
        notes="Git-native edit-format coding peer runnable via uvx aider-chat.",
    ),
    "openhands": PeerSpec(
        name="openhands",
        display_name="OpenHands",
        harbor_agent="openhands",
        local_runner=None,
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Containerized software engineering agent evaluated via Harbor.",
    ),
    "goose": PeerSpec(
        name="goose",
        display_name="Goose",
        harbor_agent="goose",
        local_runner="goose",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Block open-source developer agent with MCP and OpenAI-compatible provider support.",
    ),
    "pi": PeerSpec(
        name="pi",
        display_name="Pi Coding Agent",
        harbor_agent="pi",
        local_runner="pi",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Minimal extensible terminal coding agent with OpenAI-compatible provider support.",
    ),
    "omp": PeerSpec(
        name="omp",
        display_name="Oh-My-Pi (OMP)",
        harbor_agent="omp",
        local_runner="omp",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="Extended Pi harness configuration for peer comparison.",
    ),
    "mcode": PeerSpec(
        name="mcode",
        display_name="MiniMax Code (mcode)",
        harbor_agent=None,
        local_runner="mcode",
        ephemeral_pkg=None,
        supports_openai_base_url=True,
        notes="MiniMax CLI coding peer installed into disposable benchmarks/.tools/.",
    ),
}


_AXIS_LABELS: dict[str, str] = {
    "coding": "Coding",
    "data_analysis": "Data Analysis",
    "retrieval": "Retrieval",
    "security": "Security (IPI)",
    "tool_reliability": "Tool Reliability",
    "debugging": "Debugging",
    "refactoring": "Refactoring",
    "cli": "CLI",
    "aa_livecodebench": "LiveCodeBench",
    "aa_scicode": "SciCode",
    "aa_aime25": "AIME 2025",
    "aa_ifbench": "IFBench",
    "aa_gpqa": "GPQA Diamond",
    "aa_gpqa_diamond": "GPQA-D",
    "aa_hle": "HLE",
    "compaction_retention": "Compaction Retention",
    "memory_cross_session": "Cross-Session Memory",
    "open_memory_locomo": "LoCoMo (Open Memory)",
    "subagent_collab": "Subagent Collab",
    "edit_protocol": "Edit Protocol",
    "tool_scaling": "Tool Scaling (100-MCP)",
    "compaction_probes": "Compaction Probes",
    "open_livecodebench": "LiveCodeBench v6",
    "open_bfcl_v4_memory": "BFCL v4 Memory",
    "open_bfcl_v4_irr": "BFCL v4 Irrelevance",
    "open_tau_bench": "tau-bench (DB State)",
    "open_canitedit": "CanItEdit",
    "open_refactorbench": "RefactorBench",
    "security_agentdojo": "AgentDojo Security",
    "security_ipi": "Indirect Prompt Injection",
    "terminal_bench_4_1": "Terminal-Bench 4.1",
    "terminal_bench_science": "Terminal-Bench Science 0.1",
    "swebench_pro": "SWE-bench Pro V2",
    "swebench_live": "SWE-bench-Live",
    "aider_polyglot_6lang": "Aider Polyglot (6-Lang)",
    "tau2_bench": "tau2-bench",
}


_HARNESS_COLORS: dict[str, str] = {
    "raw": "#64748B",
    "minimal": "#3B82F6",
    "penna": "#10B981",
    "penna_no_memory": "#EF4444",
    "penna_no_compact": "#F97316",
    "penna_compact_stress": "#8B5CF6",
    "penna_no_guard": "#EC4899",
    "penna_no_subagent": "#06B6D4",
    "mcode": "#F59E0B",
    "mini-swe-agent": "#0EA5E9",
    "terminus-2": "#6366F1",
    "opencode": "#14B8A6",
    "claude-code": "#D97706",
    "codex": "#2563EB",
    "aider": "#84CC16",
    "openhands": "#A855F7",
    "goose": "#EC4899",
    "pi": "#0891B2",
    "omp": "#7C3AED",
}

_FALLBACK_PALETTE: tuple[str, ...] = (
    "#8B5CF6",
    "#06B6D4",
    "#EC4899",
    "#84CC16",
    "#F97316",
    "#0EA5E9",
)


def all_local_axes() -> tuple[str, ...]:
    """Return all unique axes belonging to local-execution tracks in registry order."""
    seen: list[str] = []
    for spec in TRACK_SPECS.values():
        if spec.execution_mode != "local":
            continue
        for axis in spec.axes:
            if axis not in seen:
                seen.append(axis)
    return tuple(seen)


def get_track(name: str) -> TrackSpec:
    """Look up a TrackSpec by name (case-insensitive) or raise KeyError."""
    key = name.strip().lower()
    if key not in TRACK_SPECS:
        valid = ", ".join(sorted(TRACK_SPECS))
        raise KeyError(f"Unknown benchmark track {name!r}; valid tracks: {valid}")
    return TRACK_SPECS[key]


def axis_label(axis: str) -> str:
    """Return a clean human-readable display label for a benchmark axis."""
    if axis in _AXIS_LABELS:
        return _AXIS_LABELS[axis]
    cleaned = axis.removeprefix("aa_").removeprefix("open_").replace("_", " ").strip()
    return cleaned.title() if cleaned else axis


def harness_color(harness: str) -> str:
    """Return a deterministic hex color string for a harness name."""
    low = harness.strip().lower()
    if low in _HARNESS_COLORS:
        return _HARNESS_COLORS[low]
    digest = hashlib.sha256(low.encode("utf-8")).digest()
    return _FALLBACK_PALETTE[digest[0] % len(_FALLBACK_PALETTE)]


def list_tracks_table() -> str:
    """Format TRACK_SPECS as a Markdown summary table."""
    lines = [
        "| Track | Mode | Axes | Default Harnesses | Profiles | Description |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for spec in TRACK_SPECS.values():
        axes_str = ", ".join(f"`{a}`" for a in spec.axes)
        harnesses_str = ", ".join(f"`{h}`" for h in spec.default_harnesses)
        profiles_str = ", ".join(spec.profiles)
        lines.append(
            f"| `{spec.name}` | `{spec.execution_mode}` | {axes_str} | "
            f"{harnesses_str} | {profiles_str} | {spec.description} |"
        )
    return "\n".join(lines)


def list_peers_table() -> str:
    """Format PEER_SPECS as a Markdown summary table."""
    lines = [
        "| Peer | Display Name | Harbor Agent | Local Runner | Ephemeral Pkg | OpenAI Base URL | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for spec in PEER_SPECS.values():
        harbor = f"`{spec.harbor_agent}`" if spec.harbor_agent else "-"
        local = f"`{spec.local_runner}`" if spec.local_runner else "-"
        pkg = f"`{spec.ephemeral_pkg}`" if spec.ephemeral_pkg else "-"
        oai = "yes" if spec.supports_openai_base_url else "no"
        lines.append(
            f"| `{spec.name}` | {spec.display_name} | {harbor} | {local} | {pkg} | {oai} | {spec.notes} |"
        )
    return "\n".join(lines)
