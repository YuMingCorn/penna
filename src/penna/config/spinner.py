"""Spinner presets, visual choices, and display-width-safe frame validation."""

from __future__ import annotations

from collections.abc import Sequence

from wcwidth import wcwidth

SPINNER_PRESETS: dict[str, tuple[str, ...]] = {
    "nib": ("·", "◇", "◈", "◆", "❖"),
    "star": ("·", "✢", "✳", "✶", "✻", "✽"),
    "braille": ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"),
    "pulse": ("▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"),
    "ascii": ("-", "\\", "|", "/"),
}
DEFAULT_SPINNER_PRESET: str = "nib"
SPINNER_PRESET_CHOICES: tuple[str, ...] = tuple(SPINNER_PRESETS)
THINKING_VISUAL_CHOICES: tuple[str, ...] = ("spinner", "minimal")

_VARIATION_SELECTOR_16 = "\ufe0f"


def _display_width(text: str) -> int:
    return sum(max(0, wcwidth(ch)) for ch in text)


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
        w = _display_width(frame)
        if w < 1:
            raise ValueError(f"spinner_custom_frames 影格 {frame!r} 顯示寬度小於 1（wcwidth={w}）")
        widths.append(w)

    if len(set(widths)) != 1:
        detail = ", ".join(f"{f!r}={w}" for f, w in zip(items, widths))
        raise ValueError(f"spinner_custom_frames 所有影格顯示寬度必須一致以避免水平抖動：{detail}")
    return tuple(items)
