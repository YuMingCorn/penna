"""Shared layout chrome, Slot-Action List strips, tab headers, option pickers, and slider controls.

Strict leaf module below concrete panels (`panel`, `model`, `plugins`, `activity`, `memory`):
depends only on stdlib, `prompt_toolkit.buffer`, `common`, `slider`, and `theme`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from prompt_toolkit.buffer import Buffer

from penna.cli.panels.common import (
    DIM,
    MUTED,
    WARN,
    Fragments,
    clip,
    cwidth,
    fit,
    inline_field_view,
)
from penna.cli.slider import (
    SliderSpec,
    render_slider_bar,
    slider_value_label,
    step_slider,
)
from penna.cli.theme import current_theme

KeyAction = Literal["noop", "move", "confirm", "cancel"]
StripActivateAction = Literal["noop", "expand", "action", "confirm_ok", "confirm_cancel"]
NARROW_STRIP_BADGE = "[操作 ▾]"
_SUBROW_INDENT = "  ↳ "


@dataclass(frozen=True)
class ActionButton:
    """One keyboard-focusable action button for inline strips or toolbars."""

    id: str
    label: str
    enabled: bool = True
    primary: bool = False
    warn: bool = False


@dataclass(frozen=True)
class ConfirmSpec:
    """In-place confirmation prompt that replaces a row's action strip buttons."""

    action_id: str
    confirm_label: str
    cancel_label: str = "取消"
    message: str = ""


def enabled_action_ids(buttons: Sequence[ActionButton]) -> tuple[str, ...]:
    """Return the ordered IDs of enabled buttons."""
    return tuple(btn.id for btn in buttons if btn.enabled)


def _default_safe_action_id(buttons: Sequence[ActionButton]) -> str | None:
    """Prefer the first enabled non-destructive button, falling back to the first enabled button."""
    first_enabled: str | None = None
    for btn in buttons:
        if not btn.enabled:
            continue
        if first_enabled is None:
            first_enabled = btn.id
        if not btn.warn:
            return btn.id
    return first_enabled


def resolve_action_focus(
    buttons: Sequence[ActionButton],
    current_id: str | None,
    *,
    prefer_id: str | None = None,
) -> str | None:
    """Keep current button focus if still enabled, otherwise pick preferred or first enabled button."""
    enabled = enabled_action_ids(buttons)
    if not enabled:
        return None
    if current_id in enabled:
        return current_id
    if prefer_id in enabled:
        return prefer_id
    return enabled[0]


def step_action_focus(
    buttons: Sequence[ActionButton],
    current_id: str | None,
    delta: int,
) -> str | None:
    """Wrap horizontal button focus across enabled buttons only."""
    enabled = enabled_action_ids(buttons)
    if not enabled:
        return None
    if current_id not in enabled:
        return enabled[0] if delta >= 0 else enabled[-1]
    idx = enabled.index(current_id)
    return enabled[(idx + delta) % len(enabled)]


@dataclass
class RowStripState:
    """Focus, narrow expansion, and in-place confirmation state for an entity row's Inline Action Strip."""

    action_id: str | None = None
    expanded: bool = False
    confirm: ConfirmSpec | None = None
    confirm_focus: Literal["confirm", "cancel"] = "cancel"

    def reset(self) -> None:
        """Reset strip state when vertical focus moves to another row."""
        self.action_id = None
        self.expanded = False
        self.confirm = None
        self.confirm_focus = "cancel"

    def resolve(self, buttons: Sequence[ActionButton]) -> str | None:
        """Resolve the focused button ID, defaulting to the first safe enabled button."""
        enabled = enabled_action_ids(buttons)
        if not enabled:
            return None
        if self.action_id in enabled:
            return self.action_id
        return _default_safe_action_id(buttons)

    def enter_confirm(self, spec: ConfirmSpec) -> None:
        """Switch the row strip into in-place confirmation, defaulting safely to cancel."""
        self.confirm = spec
        self.confirm_focus = "cancel"

    def step(self, buttons: Sequence[ActionButton], delta: int, *, narrow: bool) -> bool:
        """Step focus horizontally across confirm buttons or enabled strip buttons."""
        if self.confirm is not None:
            self.confirm_focus = "confirm" if self.confirm_focus == "cancel" else "cancel"
            return True
        if narrow and not self.expanded:
            return False
        current = self.resolve(buttons)
        nxt = step_action_focus(buttons, current, delta)
        if nxt is None:
            return False
        self.action_id = nxt
        return True

    def activate(
        self,
        buttons: Sequence[ActionButton],
        *,
        narrow: bool,
    ) -> tuple[StripActivateAction, str | None]:
        """Activate the focused strip control, expanding narrow badges or resolving confirmations."""
        if self.confirm is not None:
            spec = self.confirm
            focused = self.confirm_focus
            self.confirm = None
            self.confirm_focus = "cancel"
            if focused == "confirm":
                self.expanded = False
                return "confirm_ok", spec.action_id
            return "confirm_cancel", spec.action_id
        if narrow and not self.expanded:
            if enabled_action_ids(buttons):
                self.expanded = True
                self.action_id = self.resolve(buttons)
                return "expand", None
            return "noop", None
        chosen = self.resolve(buttons)
        if chosen is None:
            return "noop", None
        self.action_id = chosen
        return "action", chosen

    def escape(self) -> bool:
        """Unwind one strip layer (confirm -> narrow expanded sub-row); return False if already idle."""
        if self.confirm is not None:
            self.confirm = None
            self.confirm_focus = "cancel"
            return True
        if self.expanded:
            self.expanded = False
            self.action_id = None
            return True
        return False


def _strip_button_fragment(btn: ActionButton, *, focused: bool, acc: str) -> tuple[str, str]:
    if btn.enabled and focused:
        style = f"reverse bold fg:{acc}"
    elif not btn.enabled:
        style = MUTED
    elif btn.warn:
        style = f"bold {WARN}"
    elif btn.primary:
        style = f"bold fg:{acc}"
    else:
        style = ""
    return (style, f"[{btn.label}]")


def _strip_buttons_frags(
    buttons: Sequence[ActionButton],
    focused_id: str | None,
    *,
    active: bool,
    acc: str,
) -> Fragments:
    frags: Fragments = []
    for i, btn in enumerate(buttons):
        if i:
            frags.append(("", " "))
        frags.append(_strip_button_fragment(btn, focused=(active and btn.id == focused_id), acc=acc))
    return frags


def strip_buttons_width(buttons: Sequence[ActionButton]) -> int:
    """Return exact terminal cell width for compact `[label]` buttons separated by single spaces."""
    if not buttons:
        return 0
    return sum(cwidth(f"[{btn.label}]") for btn in buttons) + (len(buttons) - 1)


def strip_is_narrow(
    width: int,
    buttons: Sequence[ActionButton],
    *,
    min_label_width: int = 18,
    prefix_width: int = 2,
) -> bool:
    """Return True when inline strip buttons cannot share one row beside `min_label_width` cells."""
    if not buttons:
        return False
    return prefix_width + min_label_width + 1 + strip_buttons_width(buttons) > width


def _fit_frags(frags: Fragments, target_width: int) -> Fragments:
    """Fit styled fragments to exactly `target_width` cells, adding ellipsis when truncated."""
    if target_width <= 0:
        return []
    total = sum(cwidth(text) for _, text in frags)
    if total <= target_width:
        out = list(frags)
        if total < target_width:
            out.append(("", " " * (target_width - total)))
        return out
    if target_width == 1:
        return [("", "…")]
    out = clip(frags, target_width - 1)
    used = sum(cwidth(text) for _, text in out)
    out.append(("", "…"))
    used += 1
    if used < target_width:
        out.append(("", " " * (target_width - used)))
    return out


def render_inline_strip_row(
    label_frags: Fragments,
    buttons: Sequence[ActionButton],
    strip: RowStripState,
    width: int,
    *,
    focused: bool,
    accent: str | None = None,
    min_label_width: int = 18,
    prefix: Fragments | None = None,
) -> list[Fragments]:
    """Render an entity row with an adaptive Inline Action Strip or narrow `[操作 ▾]` sub-row."""
    acc = current_theme().accent if accent is None else accent
    pref = prefix if prefix is not None else ([(f"bold fg:{acc}", "❯ ")] if focused else [("", "  ")])
    if not focused or not buttons:
        return [clip([*pref, *label_frags], width)]

    prefix_w = sum(cwidth(text) for _, text in pref)
    narrow = strip_is_narrow(width, buttons, min_label_width=min_label_width, prefix_width=prefix_w)
    if strip.confirm is not None:
        active_buttons: Sequence[ActionButton] = (
            ActionButton("confirm", strip.confirm.confirm_label, warn=True),
            ActionButton("cancel", strip.confirm.cancel_label, primary=True),
        )
        active_focus: str | None = strip.confirm_focus
    else:
        active_buttons = buttons
        active_focus = strip.resolve(buttons)

    active_w = strip_buttons_width(active_buttons)
    if not narrow and prefix_w + min_label_width + 1 + active_w <= width:
        label_room = width - prefix_w - active_w - 1
        row: Fragments = [
            *pref,
            *_strip_buttons_frags(active_buttons, active_focus, active=True, acc=acc),
            ("", " "),
            *_fit_frags(label_frags, label_room),
        ]
        return [clip(row, width)]

    if not strip.expanded and strip.confirm is None:
        badge_w = cwidth(NARROW_STRIP_BADGE)
        if prefix_w + badge_w >= width:
            return [clip([*pref, *label_frags], width)]
        label_room = max(0, width - prefix_w - badge_w - 1)
        row = [
            *pref,
            (f"reverse bold fg:{acc}", NARROW_STRIP_BADGE),
            ("", " "),
            *_fit_frags(label_frags, label_room),
        ]
        return [clip(row, width)]

    lines: list[Fragments] = [clip([*pref, *label_frags], width)]
    indent_w = cwidth(_SUBROW_INDENT)
    if indent_w + active_w <= width:
        sub_row: Fragments = [
            (DIM, _SUBROW_INDENT),
            *_strip_buttons_frags(active_buttons, active_focus, active=True, acc=acc),
        ]
        lines.append(clip(sub_row, width))
    else:
        for btn in active_buttons:
            lines.append(
                clip(
                    [
                        (DIM, _SUBROW_INDENT),
                        _strip_button_fragment(btn, focused=(btn.id == active_focus), acc=acc),
                    ],
                    width,
                )
            )
    return lines


def render_creation_slot(
    label: str,
    *,
    focused: bool,
    width: int,
    editing: bool = False,
    field: Buffer | None = None,
    placeholder: str = "",
    accent: str | None = None,
) -> Fragments:
    """Render a tail Creation Slot button that transforms in place into a single-line input."""
    acc = current_theme().accent if accent is None else accent
    if editing and field is not None:
        field_w = max(1, width - 2)
        return clip(
            [(f"bold fg:{acc}", "❯ "), *inline_field_view(field, field_w, placeholder=placeholder)],
            width,
        )
    if focused:
        return clip([(f"bold fg:{acc}", "❯ "), (f"reverse bold fg:{acc}", f"[ {label} ]")], width)
    return clip([("", "  "), (MUTED, f"[ {label} ]")], width)


def _toolbar_item_frags(
    btn: ActionButton,
    *,
    active: bool,
    focused_id: str | None,
    editing_id: str | None,
    field: Buffer | None,
    max_width: int,
    acc: str,
) -> Fragments:
    if editing_id is not None and btn.id == editing_id and field is not None:
        clean = btn.label.rstrip("…").rstrip()
        head = f"[ {clean}: "
        tail = " ]"
        room = max(4, max_width - cwidth(head) - cwidth(tail))
        field_w = min(room, max(8, cwidth(field.text) + 2))
        return [
            (f"bold fg:{acc}", head),
            *inline_field_view(field, field_w),
            (f"bold fg:{acc}", tail),
        ]
    return [_strip_button_fragment(btn, focused=(active and btn.id == focused_id), acc=acc)]


def _window_toolbar_items(
    items: Sequence[tuple[str, Fragments, int]],
    target_idx: int,
    avail: int,
) -> tuple[int, int]:
    """Return inclusive `[lo, hi]` slice keeping `target_idx` visible within `avail` cells."""
    n = len(items)
    if n == 0:
        return 0, -1
    total = sum(w for _, _, w in items) + (n - 1)
    if total <= avail:
        return 0, n - 1

    lo = hi = max(0, min(n - 1, target_idx))
    used = items[lo][2]

    def _marker_cost(left_i: int, right_i: int) -> int:
        return (2 if left_i > 0 else 0) + (2 if right_i < n - 1 else 0)

    while True:
        expanded = False
        if hi + 1 < n:
            nxt_w = used + 1 + items[hi + 1][2]
            if nxt_w + _marker_cost(lo, hi + 1) <= avail:
                hi += 1
                used = nxt_w
                expanded = True
        if lo - 1 >= 0:
            nxt_w = used + 1 + items[lo - 1][2]
            if nxt_w + _marker_cost(lo - 1, hi) <= avail:
                lo -= 1
                used = nxt_w
                expanded = True
        if not expanded:
            break
    return lo, hi


def render_toolbar_row(
    buttons: Sequence[ActionButton],
    focused_id: str | None,
    width: int,
    *,
    active: bool,
    accent: str | None = None,
    editing_id: str | None = None,
    field: Buffer | None = None,
    suffix: Sequence[tuple[str, str]] = (),
) -> Fragments:
    """Render a focusable top Toolbar Row with inline field editing and horizontal scroll windowing."""
    acc = current_theme().accent if accent is None else accent
    lead: Fragments = [(f"bold fg:{acc}", "❯ ")] if active else [("", "  ")]
    suffix_w = sum(cwidth(text) for _, text in suffix)
    avail = max(0, width - 2 - (1 + suffix_w if suffix else 0))

    items: list[tuple[str, Fragments, int]] = []
    target_idx = 0
    for i, btn in enumerate(buttons):
        frags = _toolbar_item_frags(
            btn,
            active=active,
            focused_id=focused_id,
            editing_id=editing_id,
            field=field,
            max_width=avail if avail > 0 else width,
            acc=acc,
        )
        items.append((btn.id, frags, sum(cwidth(text) for _, text in frags)))
        if editing_id is not None and btn.id == editing_id:
            target_idx = i
        elif editing_id is None and btn.id == focused_id:
            target_idx = i

    lo, hi = _window_toolbar_items(items, target_idx, avail)
    out: Fragments = list(lead)
    if lo > 0:
        out.append((MUTED, "◂ "))
    for i in range(lo, hi + 1):
        if i > lo:
            out.append(("", " "))
        out.extend(items[i][1])
    if hi < len(items) - 1:
        out.append((MUTED, " ▸"))
    if suffix:
        out.append(("", " "))
        out.extend(suffix)
    return clip(out, width)


def render_panel_frame(
    title: Fragments,
    body_lines: Sequence[Fragments],
    width: int,
    body_height: int,
    *,
    subtitle: Fragments | None = None,
    toolbar: Fragments | None = None,
    footer: Fragments | None = None,
    toast: Sequence[tuple[str, str]] | None = None,
) -> Fragments:
    """Assemble standard panel chrome with optional subtitle, top toolbar, footer, and toast."""
    padded = list(body_lines[:max(0, body_height)])
    if len(padded) < body_height:
        padded.extend([] for _ in range(body_height - len(padded)))
    lines: list[Fragments] = [clip(title, width)]
    if subtitle is not None:
        lines.append(clip(subtitle, width))
    if toolbar is not None:
        lines.append(clip(toolbar, width))
    lines.append([(DIM, "─" * width)])
    lines.extend(padded)
    if footer is not None:
        lines.append(clip(footer, width))
    if toast:
        lines.append(clip(list(toast), width))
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
    focused: bool = False,
) -> Fragments:
    """Render a panel tab header with distinct visual cues for D-pad tab focus."""
    acc = current_theme().accent if accent is None else accent
    sep = separator if separator is not None else (("", " ") if style_mode == "reverse" else None)
    focus_lead = "❯ " if focused else ""
    use_full = True
    if width is not None and (short_labels is not None or hide_prefix_when_narrow):
        sep_w = cwidth(sep[1]) if sep is not None else 0
        total_w = cwidth(focus_lead) + cwidth(prefix) + (sep_w if style_mode == "reverse" and prefix else 0)
        if style_mode == "reverse":
            total_w += sum(cwidth(f" {label} ") + sep_w for _, label in tabs)
        else:
            total_w += sum(cwidth(f" [{label}] ") for _, label in tabs)
            if sep is not None and len(tabs) > 1:
                total_w += sep_w * (len(tabs) - 1)
        total_w += sum(cwidth(part) for _, part in suffix)
        use_full = total_w <= width

    frags: Fragments = []
    if focused:
        frags.append((f"bold fg:{acc}", focus_lead))
    show_prefix = bool(prefix) and (use_full or not hide_prefix_when_narrow)
    if show_prefix:
        frags.append((f"bold fg:{acc}", prefix))
        if style_mode == "reverse" and sep is not None:
            frags.append(sep)

    for i, (key, full_label) in enumerate(tabs):
        label = full_label if (use_full or short_labels is None) else short_labels.get(key, full_label)
        is_active = key == active
        if style_mode == "reverse":
            if is_active:
                style = f"reverse bold fg:{acc}" if focused else f"bold underline fg:{acc}"
            else:
                style = MUTED
            frags.append((style, f" {label} "))
            if sep is not None:
                frags.append(sep)
        else:
            if i and sep is not None:
                frags.append(sep)
            text = f" [{label}] " if is_active else f" {label} "
            if is_active:
                style = f"reverse bold fg:{acc}" if focused else f"bold fg:{acc}"
            else:
                style = DIM
            frags.append((style, text))

    if suffix:
        frags.extend(suffix)
    return frags


def step_option_key(count: int, index: int, key: str) -> tuple[KeyAction, int]:
    """Handle one strict D-pad key (`left`, `right`, `enter`, `escape`, `c-c`) for a wrapping option picker."""
    if count <= 0:
        return "cancel", 0
    idx = index % count
    if key in ("escape", "c-c"):
        return "cancel", idx
    if key == "left":
        return "move", (idx - 1) % count
    if key == "right":
        return "move", (idx + 1) % count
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
    """Handle one strict D-pad key (`left`, `right`, `enter`, `escape`, `c-c`) for a clamped `SliderSpec`."""
    idx = max(0, min(len(spec.stops) - 1, index))
    if key in ("escape", "c-c"):
        return "cancel", idx
    if key == "left":
        return "move", step_slider(spec, idx, -1)
    if key == "right":
        return "move", step_slider(spec, idx, 1)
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

    def value_label(self, current: object, *, format_custom: Callable[[Any], str] | None = None) -> str:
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
    """Standalone fullscreen horizontal Stepped Slider prompt using the strict 6-key D-pad contract."""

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
    def selected_value(self) -> object:
        return self.spec.stops[self.index]

    def render(self, width: int, height: int) -> Fragments:
        accent = current_theme().accent
        width = max(24, width)
        inner_w = max(16, width - 4)
        track_w = min(24, max(12, width // 3))
        subtitle_frags: Fragments | None = [(WARN, f" {self.subtitle}")] if self.subtitle else None
        body_h = max(4, height - (3 if subtitle_frags is not None else 2))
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
        return
