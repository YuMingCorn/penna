"""Customizable thinking visuals, spinner presets, width-safe frame validation, and text shimmer."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.utils import get_cwidth

SPINNER_PRESETS: dict[str, tuple[str, ...]] = {
    "star": ("·", "✢", "✳", "✶", "✻", "✽"),
    "braille": ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"),
    "pulse": ("▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"),
    "ascii": ("-", "\\", "|", "/"),
}
SPINNER_PRESET_CHOICES: tuple[str, ...] = tuple(SPINNER_PRESETS)
THINKING_VISUAL_CHOICES: tuple[str, ...] = ("spinner", "minimal")

_VARIATION_SELECTOR_16 = "\ufe0f"


@dataclass(frozen=True)
class SpinnerSpec:
    visual: str = "spinner"
    preset: str = "star"
    custom_frames: tuple[str, ...] = ()
    interval_ms: int = 100
    ping_pong: bool = True
    shimmer: bool = True
    reduced_motion: bool = False


def validate_custom_frames(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Validate custom spinner frames so every frame has an identical display width >= 1."""
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return ()
        items = [part.strip() for part in stripped.split(",")]
    else:
        items = [str(part).strip() for part in raw]
        if not items:
            return ()

    widths: list[int] = []
    for idx, frame in enumerate(items):
        if not frame:
            raise ValueError(f"spinner_custom_frames 第 {idx + 1} 個影格不可為空")
        if _VARIATION_SELECTOR_16 in frame:
            raise ValueError(
                f"spinner_custom_frames 影格 {frame!r} 包含變體選擇符 U+FE0F（在終端機寬度不一致，會造成水平抖動）"
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in frame):
            raise ValueError(f"spinner_custom_frames 影格 {frame!r} 不可包含控制字元")
        w = get_cwidth(frame)
        if w < 1:
            raise ValueError(f"spinner_custom_frames 影格 {frame!r} 顯示寬度小於 1（wcwidth={w}）")
        widths.append(w)

    if len(set(widths)) != 1:
        detail = ", ".join(f"{f!r}={w}" for f, w in zip(items, widths))
        raise ValueError(f"spinner_custom_frames 所有影格顯示寬度必須一致以避免水平抖動：{detail}")
    return tuple(items)


def _can_encode_all(frames: tuple[str, ...], encoding: str) -> bool:
    try:
        for frame in frames:
            frame.encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def resolve_frames(spec: SpinnerSpec, *, encoding: str = "utf-8") -> tuple[str, ...]:
    """Resolve the active frame sequence, handling custom frames, encoding fallback, reduced motion, and ping-pong."""
    base = spec.custom_frames if spec.custom_frames else SPINNER_PRESETS.get(spec.preset, SPINNER_PRESETS["star"])
    if not base:
        base = SPINNER_PRESETS["star"]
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
    from .theme import no_color_enabled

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
    preset = str(getattr(cfg, "spinner_preset", "star") or "star").strip().lower()
    if preset not in SPINNER_PRESETS:
        preset = "star"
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
