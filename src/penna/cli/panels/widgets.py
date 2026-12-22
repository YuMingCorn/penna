"""Shared layout chrome, tab headers, option pickers, and slider controls for CLI panels.

Strict leaf module below concrete panels (`panel`, `model`, `plugins`, `activity`, `memory`):
depends only on stdlib, `common`, `slider`, and `theme`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from prompt_toolkit.buffer import Buffer

from penna.cli.panels.common import DIM, MUTED, WARN, Fragments, clip, cwidth, fit
from penna.cli.slider import (
    SliderSpec,
    render_slider_bar,
    slider_value_label,
    step_slider,
)
from penna.cli.theme import current_theme

KeyAction = Literal["noop", "move", "confirm", "cancel"]


def render_panel_frame(
    title: Fragments,
    body_lines: Sequence[Fragments],
    hint: Fragments,
    width: int,
    body_height: int,
    *,
    subtitle: Fragments | None = None,
    footer: Fragments | None = None,
    toast: Sequence[tuple[str, str]] | None = None,
) -> Fragments:
    """Assemble standard panel chrome: clipped header, rule, padded body, optional footer, optional toast, hint."""
    padded = list(body_lines[:max(0, body_height)])
    if len(padded) < body_height:
        padded.extend([] for _ in range(body_height - len(padded)))
    lines: list[Fragments] = [clip(title, width)]
    if subtitle is not None:
        lines.append(clip(subtitle, width))
    lines.append([(DIM, "─" * width)])
    lines.extend(padded)
    if footer is not None:
        lines.append(clip(footer, width))
    if toast:
        lines.append(clip(list(toast), width))
    lines.append(clip(hint, width))
    out: Fragments = []
    for i, line in enumerate(lines):
        if i:
            out.append(("", "\n"))
        out.extend(line)
    return out


def render_tab_bar(
    tabs: Sequence[tuple[str, str]],
    active: str,
    *,
    prefix: str = "",
    suffix: Sequence[tuple[str, str]] = (),
    short_labels: Mapping[str, str] | None = None,
    width: int | None = None,
    style_mode: Literal["reverse", "bracket"] = "reverse",
    separator: tuple[str, str] | None = None,
    accent: str | None = None,
    hide_prefix_when_narrow: bool = False,
) -> Fragments:
    """Render a panel tab header in either reverse-highlight or bracketed style."""
    acc = current_theme().accent if accent is None else accent
    sep = separator if separator is not None else (("", " ") if style_mode == "reverse" else None)
    use_full = True
    if width is not None and (short_labels is not None or hide_prefix_when_narrow):
        sep_w = cwidth(sep[1]) if sep is not None else 0
        total_w = (cwidth(prefix) + (sep_w if style_mode == "reverse" and prefix else 0))
        if style_mode == "reverse":
            total_w += sum(cwidth(f" {label} ") + sep_w for _, label in tabs)
        else:
            total_w += sum(cwidth(f" [{label}] ") for _, label in tabs)
            if sep is not None and len(tabs) > 1:
                total_w += sep_w * (len(tabs) - 1)
        total_w += sum(cwidth(part) for _, part in suffix)
        use_full = total_w <= width

    frags: Fragments = []
    show_prefix = bool(prefix) and (use_full or not hide_prefix_when_narrow)
    if show_prefix:
        frags.append((f"bold fg:{acc}", prefix))
        if style_mode == "reverse" and sep is not None:
            frags.append(sep)

    for i, (key, full_label) in enumerate(tabs):
        label = full_label if (use_full or short_labels is None) else short_labels.get(key, full_label)
        is_active = key == active
        if style_mode == "reverse":
            frags.append((f"reverse bold fg:{acc}" if is_active else MUTED, f" {label} "))
            if sep is not None:
                frags.append(sep)
        else:
            if i and sep is not None:
                frags.append(sep)
            text = f" [{label}] " if is_active else f" {label} "
            frags.append((f"bold fg:{acc}" if is_active else DIM, text))

    if suffix:
        frags.extend(suffix)
    return frags


def step_option_key(count: int, index: int, key: str) -> tuple[KeyAction, int]:
    """Handle one navigation/confirmation key for a wrapping horizontal option picker."""
    if count <= 0:
        return "cancel", 0
    idx = index % count
    if key in ("escape", "c-c", "c-d"):
        return "cancel", idx
    if key in ("left", "up", "s-tab"):
        return "move", (idx - 1) % count
    if key in ("right", "down", "tab"):
        return "move", (idx + 1) % count
    if key == "home":
        return "move", 0
    if key == "end":
        return "move", count - 1
    if key == "enter":
        return "confirm", idx
    return "noop", idx


def render_option_pills(
    options: Sequence[Any],
    active_index: int,
    *,
    width: int,
    picking: bool = True,
    accent: str | None = None,
    truncate: bool = True,
) -> Fragments:
    """Render horizontal option pills padded to `width` cells."""
    acc = current_theme().accent if accent is None else accent
    out: Fragments = []
    used = 0
    for i, opt in enumerate(options):
        label = f" {opt} "
        lw = cwidth(label)
        if truncate and used + lw > width:
            break
        if i == active_index:
            style = f"reverse bold fg:{acc}" if picking else f"bold fg:{acc}"
        else:
            style = MUTED
        out.append((style, label))
        used += lw
    if width > used:
        out.append(("", " " * (width - used)))
    return out


@dataclass(frozen=True)
class OptionPicker:
    """Immutable helper binding options and active index to the shared option picker rules."""

    options: tuple[Any, ...]
    index: int = 0

    def step(self, key: str) -> tuple[KeyAction, int]:
        return step_option_key(len(self.options), self.index, key)

    def render_pills(
        self,
        width: int,
        *,
        picking: bool = True,
        accent: str | None = None,
        truncate: bool = True,
    ) -> Fragments:
        return render_option_pills(
            self.options,
            self.index,
            width=width,
            picking=picking,
            accent=accent,
            truncate=truncate,
        )


def step_slider_key(spec: SliderSpec, index: int, key: str) -> tuple[KeyAction, int]:
    """Handle one key press for a clamped discrete `SliderSpec`."""
    idx = max(0, min(len(spec.stops) - 1, index))
    if key in ("escape", "c-c", "c-d"):
        return "cancel", idx
    if key in ("left", "up", "s-tab"):
        return "move", step_slider(spec, idx, -1)
    if key in ("right", "down", "tab"):
        return "move", step_slider(spec, idx, 1)
    if key == "home":
        return "move", 0
    if key == "end":
        return "move", len(spec.stops) - 1
    if key == "enter":
        return "confirm", idx
    return "noop", idx


def render_slider_fragments(
    spec: SliderSpec,
    index: int,
    *,
    width: int,
    reverse: bool = False,
    padded: bool = False,
    accent: str | None = None,
    track_width: int = 12,
    active: bool = True,
    label_override: str | None = None,
    style_override: str | None = None,
) -> Fragments:
    """Render a Stepped Slider track fitted to `width` cells."""
    acc = current_theme().accent if accent is None else accent
    bar = render_slider_bar(
        spec,
        index,
        track_width=track_width,
        active=active,
        label_override=label_override,
    )
    text = f" {bar} " if padded else bar
    if style_override is not None:
        style = style_override
    elif not active:
        style = ""
    else:
        style = f"reverse bold fg:{acc}" if reverse else f"bold fg:{acc}"
    return [(style, fit(text, width))]


@dataclass(frozen=True)
class SliderControl:
    """Interactive key-stepping and rendering wrapper over `penna.cli.slider.SliderSpec`."""

    spec: SliderSpec
    index: int = 0

    def step(self, key: str) -> tuple[KeyAction, int]:
        return step_slider_key(self.spec, self.index, key)

    def value_label(self, current: Any, *, format_custom: Callable[[Any], str] | None = None) -> str:
        return slider_value_label(self.spec, current, format_custom=format_custom)

    def render(
        self,
        width: int,
        *,
        reverse: bool = False,
        padded: bool = False,
        accent: str | None = None,
        track_width: int = 12,
        active: bool = True,
        label_override: str | None = None,
        style_override: str | None = None,
    ) -> Fragments:
        return render_slider_fragments(
            self.spec,
            self.index,
            width=width,
            reverse=reverse,
            padded=padded,
            accent=accent,
            track_width=track_width,
            active=active,
            label_override=label_override,
            style_override=style_override,
        )


@dataclass
class SliderPromptPanel:
    """Standalone fullscreen horizontal Stepped Slider prompt (e.g. for `/effort`)."""

    title: str
    spec: SliderSpec
    index: int
    subtitle: str = ""
    closed: bool = False
    editing: bool = False
    confirmed: bool = False
    field: Buffer = field(default_factory=lambda: Buffer(multiline=False), repr=False)

    def __post_init__(self) -> None:
        self.index = max(0, min(len(self.spec.stops) - 1, self.index))

    @property
    def selected_value(self) -> Any:
        return self.spec.stops[self.index]

    def render(self, width: int, height: int) -> Fragments:
        accent = current_theme().accent
        width = max(24, width)
        inner_w = max(16, width - 4)
        track_w = min(24, max(12, width // 3))
        subtitle_frags: Fragments | None = [(WARN, f" {self.subtitle}")] if self.subtitle else None
        body_h = max(4, height - (4 if subtitle_frags is not None else 3))
        track_line: Fragments = [("", "  ")]
        track_line.extend(
            SliderControl(self.spec, self.index).render(
                inner_w, reverse=True, padded=True, track_width=track_w,
            )
        )
        pills_line: Fragments = [("", "  ")]
        pills_line.extend(
            OptionPicker(self.spec.labels, self.index).render_pills(
                inner_w, picking=False, truncate=False,
            )
        )
        body: list[Fragments] = [
            [],
            track_line,
            [],
            pills_line,
        ]
        return render_panel_frame(
            [(f"bold fg:{accent}", f" {self.title} ")],
            body,
            [(DIM, " ←/→ 或 h/l 調整 · Home/End 首尾 · Enter 確認 · Esc/q 取消")],
            width,
            body_h,
            subtitle=subtitle_frags,
        )

    def handle(self, key: str) -> None:
        action, nxt = SliderControl(self.spec, self.index).step(key)
        if action == "cancel":
            self.confirmed = False
            self.closed = True
        elif action == "move":
            self.index = nxt
        elif action == "confirm":
            self.confirmed = True
            self.closed = True

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if text == "q":
            self.confirmed = False
            self.closed = True
        elif text in ("h", "l", "g", "G"):
            self.handle({"h": "left", "l": "right", "g": "home", "G": "end"}[text])
