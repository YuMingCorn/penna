"""Shared discrete Stepped Slider and Stepper primitives for TUI panels (ADR 0007, ADR 0004).

Pure value-to-stop mapping and track rendering so SettingsPanel and NodeForm
share one constrained-input contract without duplicating step or clamp logic.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

CUSTOM_SENTINEL = "__custom__"
SliderStop = int | float | str | None


@dataclass(frozen=True)
class SliderSpec:
    """Ordered discrete stops for a Stepped Slider or Stepper control."""

    stops: tuple[SliderStop, ...]
    labels: tuple[str, ...]
    allow_custom: bool = False
    show_bar: bool = True
    unit: str = ""
    hint: str = ""

    def __post_init__(self) -> None:
        if len(self.stops) != len(self.labels):
            raise ValueError("stops and labels must have the same length")
        if not self.stops:
            raise ValueError("SliderSpec requires at least one stop")


def _fmt_number(value: object, unit: str = "") -> str:
    if isinstance(value, float):
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        if text == "-0":
            text = "0"
    else:
        text = str(value)
    return f"{text}{unit}" if unit else text


def numeric_slider(
    min_value: int | float,
    max_value: int | float,
    step: int | float,
    *,
    include_auto: bool = False,
    auto_label: str = "auto",
    unit: str = "",
    allow_custom: bool = False,
    show_bar: bool = True,
    hint: str = "",
) -> SliderSpec:
    """Build an exact Decimal-stepped numeric SliderSpec with optional leading `auto` stop."""
    d_min = Decimal(str(min_value))
    d_max = Decimal(str(max_value))
    d_step = Decimal(str(step))
    if d_step <= 0 or d_max < d_min:
        raise ValueError("Invalid numeric_slider bounds")
    is_int = isinstance(min_value, int) and isinstance(max_value, int) and isinstance(step, int)
    stops: list[SliderStop] = []
    labels: list[str] = []
    if include_auto:
        stops.append(None)
        labels.append(auto_label)
    cur = d_min
    while cur <= d_max:
        val: int | float = int(cur) if is_int else float(cur)
        stops.append(val)
        labels.append(_fmt_number(val, unit))
        cur += d_step
    if stops[-1] != (int(d_max) if is_int else float(d_max)):
        end_val: int | float = int(d_max) if is_int else float(d_max)
        stops.append(end_val)
        labels.append(_fmt_number(end_val, unit))
    if allow_custom:
        stops.append(CUSTOM_SENTINEL)
        labels.append("自訂…")
    return SliderSpec(
        stops=tuple(stops),
        labels=tuple(labels),
        allow_custom=allow_custom,
        show_bar=show_bar,
        unit=unit,
        hint=hint,
    )


def preset_slider(
    items: Sequence[tuple[SliderStop, str]],
    *,
    allow_custom: bool = False,
    show_bar: bool = True,
    unit: str = "",
    hint: str = "",
) -> SliderSpec:
    """Build a SliderSpec from explicit `(value, label)` stop pairs."""
    stops = [v for v, _ in items]
    labels = [lbl for _, lbl in items]
    if allow_custom:
        stops.append(CUSTOM_SENTINEL)
        labels.append("自訂…")
    return SliderSpec(
        stops=tuple(stops),
        labels=tuple(labels),
        allow_custom=allow_custom,
        show_bar=show_bar,
        unit=unit,
        hint=hint,
    )


def slider_index(spec: SliderSpec, current: object) -> int:
    """Locate the stop index matching `current` (nearest numeric stop if in between)."""
    for idx, stop in enumerate(spec.stops):
        if stop is CUSTOM_SENTINEL:
            continue
        if stop == current:
            return idx
        if (
            isinstance(stop, (int, float))
            and not isinstance(stop, bool)
            and isinstance(current, (int, float))
            and not isinstance(current, bool)
            and abs(float(stop) - float(current)) < 1e-9
        ):
            return idx
    if current is None:
        return 0
    if isinstance(current, (int, float)) and not isinstance(current, bool):
        best_idx = 0
        best_dist = float("inf")
        for idx, stop in enumerate(spec.stops):
            if isinstance(stop, (int, float)) and not isinstance(stop, bool):
                dist = abs(float(stop) - float(current))
                if dist < best_dist:
                    best_dist = dist
                    best_idx = idx
        if best_dist < float("inf"):
            return best_idx
    if spec.allow_custom:
        return len(spec.stops) - 1
    return 0


def step_slider(spec: SliderSpec, index: int, delta: int) -> int:
    """Move `index` by `delta`, clamped strictly to `[0, len(spec.stops) - 1]`."""
    return max(0, min(len(spec.stops) - 1, index + delta))


def render_slider_bar(
    spec: SliderSpec,
    index: int,
    *,
    track_width: int = 12,
    active: bool = True,
    label_override: str | None = None,
) -> str:
    """Render a compact visual stepped track plus the active stop label."""
    idx = max(0, min(len(spec.stops) - 1, index))
    label = spec.labels[idx] if label_override is None else label_override
    if not spec.show_bar:
        return f"◀ {label} ▶" if active else label
    bar_stops = [i for i, s in enumerate(spec.stops) if s is not CUSTOM_SENTINEL]
    if idx not in bar_stops or len(bar_stops) <= 1:
        return f"◀ {label} ▶" if active else label
    pos = bar_stops.index(idx)
    span = len(bar_stops) - 1
    w = max(4, track_width)
    knob = round(pos * (w - 1) / span)
    filled = "━" * knob
    rest = "─" * (w - 1 - knob)
    if active:
        return f"◀ {filled}●{rest} ▶ {label}"
    return f"{filled}●{rest} {label}"


def slider_value_label(
    spec: SliderSpec,
    current: object,
    *,
    format_custom: Callable[..., str] | None = None,
) -> str:
    """Format a collapsed display label for `current` under `spec`."""
    for stop, label in zip(spec.stops, spec.labels):
        if stop is CUSTOM_SENTINEL:
            continue
        if stop == current:
            return label
        if (
            isinstance(stop, (int, float))
            and not isinstance(stop, bool)
            and isinstance(current, (int, float))
            and not isinstance(current, bool)
            and abs(float(stop) - float(current)) < 1e-9
        ):
            return label
    if current is None:
        return "auto"
    if format_custom is not None:
        return format_custom(current)
    return _fmt_number(current, spec.unit)
