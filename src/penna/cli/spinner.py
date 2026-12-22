"""Customizable thinking visuals, spinner presets, width-safe frame validation, and text shimmer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from penna.config.spinner import (
    DEFAULT_SPINNER_PRESET,
    SPINNER_PRESETS,
    THINKING_VISUAL_CHOICES,
    validate_custom_frames,
)

THINKING_VERBS: tuple[str, ...] = (
    "Pondering",
    "Synthesizing",
    "Ruminating",
    "Analyzing",
    "Reasoning",
    "Evaluating",
    "Connecting",
    "Mapping",
    "Weighing",
    "Tracing",
    "Distilling",
    "Composing",
    "Refining",
    "Inspecting",
    "Checking",
    "Framing",
    "Focusing",
    "Thinking",
)
THINKING_VERB_INTERVAL_S: float = 4.5


@dataclass(frozen=True)
class SpinnerSpec:
    visual: str = "spinner"
    preset: str = DEFAULT_SPINNER_PRESET
    custom_frames: tuple[str, ...] = ()
    interval_ms: int = 100
    ping_pong: bool = True
    shimmer: bool = True
    reduced_motion: bool = False
    spinner_verbs: bool = True


def thinking_verb_at(spec: SpinnerSpec, request_started: float | None, now: float) -> str | None:
    """Return a slowly rotating thinking verb, or None when reduced_motion/minimal/disabled."""
    if spec.reduced_motion or spec.visual == "minimal" or not spec.spinner_verbs:
        return None
    start = request_started if request_started is not None else now
    elapsed = max(0.0, now - start)
    seed = int(start * 1000) % len(THINKING_VERBS)
    step = int(elapsed // THINKING_VERB_INTERVAL_S)
    return THINKING_VERBS[(seed + step) % len(THINKING_VERBS)]


def _can_encode_all(frames: tuple[str, ...], encoding: str) -> bool:
    try:
        for frame in frames:
            frame.encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def resolve_frames(spec: SpinnerSpec, *, encoding: str = "utf-8") -> tuple[str, ...]:
    """Resolve the active frame sequence, handling custom frames, encoding fallback, reduced motion, and ping-pong."""
    base = spec.custom_frames if spec.custom_frames else SPINNER_PRESETS.get(spec.preset, SPINNER_PRESETS[DEFAULT_SPINNER_PRESET])
    if not base:
        base = SPINNER_PRESETS[DEFAULT_SPINNER_PRESET]
    if not _can_encode_all(base, encoding):
        base = SPINNER_PRESETS["ascii"]
    if spec.visual == "minimal" or spec.reduced_motion:
        return (base[0],)
    if spec.ping_pong and len(base) > 2:
        return base + base[-2:0:-1]
    return base


def frame_at(spec: SpinnerSpec, step: int, *, encoding: str = "utf-8") -> str:
    frames = resolve_frames(spec, encoding=encoding)
    return frames[step % len(frames)]


def shimmer_fragments(
    text: str,
    step: int,
    *,
    base_style: str,
    peak_style: str,
    enabled: bool,
    reduced_motion: bool = False,
) -> list[tuple[str, str]]:
    """Return formatted fragments for activity text, with optional subtle shimmer sweep."""
    if not text:
        return []
    from penna.cli.theme import no_color_enabled

    if no_color_enabled():
        return [("", text)]
    if not enabled or reduced_motion:
        return [(base_style, text)]

    n = len(text)
    start = step % n
    end = min(n, start + 2)
    out: list[tuple[str, str]] = []
    if start > 0:
        out.append((base_style, text[:start]))
    out.append((peak_style, text[start:end]))
    if end < n:
        out.append((base_style, text[end:]))
    return out


def spinner_spec_from_config(cfg: Any) -> SpinnerSpec:
    """Build a SpinnerSpec from a Config or config-like namespace."""
    if cfg is None:
        return SpinnerSpec()
    visual = str(getattr(cfg, "thinking_visual", "spinner") or "spinner").strip().lower()
    if visual not in THINKING_VISUAL_CHOICES:
        visual = "spinner"
    preset = str(getattr(cfg, "spinner_preset", DEFAULT_SPINNER_PRESET) or DEFAULT_SPINNER_PRESET).strip().lower()
    if preset not in SPINNER_PRESETS:
        preset = DEFAULT_SPINNER_PRESET
    raw_custom = getattr(cfg, "spinner_custom_frames", "") or ""
    try:
        custom_frames = validate_custom_frames(raw_custom)
    except ValueError:
        custom_frames = ()
    try:
        interval_ms = int(getattr(cfg, "spinner_interval_ms", 100))
    except (TypeError, ValueError):
        interval_ms = 100
    interval_ms = max(60, min(500, interval_ms))
    return SpinnerSpec(
        visual=visual,
        preset=preset,
        custom_frames=custom_frames,
        interval_ms=interval_ms,
        ping_pong=bool(getattr(cfg, "spinner_ping_pong", True)),
        shimmer=bool(getattr(cfg, "spinner_shimmer", True)),
        reduced_motion=bool(getattr(cfg, "prefers_reduced_motion", False)),
    )
