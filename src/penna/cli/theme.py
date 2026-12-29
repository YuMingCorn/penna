"""Terminal color theme definitions and active theme lookup."""

from __future__ import annotations

from typing import NamedTuple

from penna.config.primitives import env_raw

RGB = tuple[int, int, int]
Stops = tuple[tuple[float, RGB], ...]


class Theme(NamedTuple):
    name: str
    label: str
    accent: str
    brand_colors: tuple[str, ...]
    highlight_fg: str
    highlight_bg: str
    secondary: str
    thinking_star: str
    echo_bar: str
    vane_stops: Stops
    highlight_stops: Stops
    shadow_stops: Stops
    rachis_stops: Stops
    # 介面的細節色：輸入框上方的分隔線、次要的數字、提問的提示文字、狀態列的上下行 token（Sunset）
    rule: str = "#4a2c22"
    muted: str = "#a8a29e"
    info: str = "#fdba74"
    info_alt: str = "#f9a8d4"
    context_colors: tuple[str, str, str, str, str, str, str] = (
        "#fb923c", "#fbbf24", "#fde047", "#f43f5e", "#fdba74", "#d946ef", "#fda4af",
    )
    accent_soft: str = "#fdba74"
    fg_secondary: str = "#78716c"
    status_running: str = "#fb923c"
    status_success: str = "#16a34a"
    status_warn: str = "#d97706"
    status_error: str = "#dc2626"
    diff_add: str = "#16a34a"
    diff_del: str = "#dc2626"
    mode_plan: str = "#a855f7"
    mode_auto: str = "#d97706"
    mode_accept_edits: str = "#10b981"


def no_color_enabled() -> bool:
    return bool(env_raw("NO_COLOR"))


SUNSET = Theme(
    name="sunset",
    label="暖陽珊瑚",
    accent="#fb923c",
    brand_colors=("#fde047", "#fbbf24", "#fb923c", "#f43f5e", "#d946ef"),
    highlight_fg="#f59e0b",
    highlight_bg="#5c2818",
    secondary="#fda4af",
    thinking_star="#fb923c",
    echo_bar="#f43f5e",
    vane_stops=(
        (0.00, (253, 224, 71)),
        (0.28, (251, 146, 60)),
        (0.60, (244, 63, 94)),
        (0.85, (217, 70, 239)),
        (1.00, (168, 85, 247)),
    ),
    highlight_stops=(
        (0.00, (254, 249, 195)),
        (0.35, (254, 215, 170)),
        (0.70, (254, 205, 211)),
        (1.00, (245, 208, 254)),
    ),
    shadow_stops=(
        (0.00, (202, 138, 4)),
        (0.35, (194, 65, 12)),
        (0.70, (159, 18, 57)),
        (1.00, (112, 26, 117)),
    ),
    rachis_stops=(
        (0.00, (255, 255, 255)),
        (0.45, (254, 243, 199)),
        (1.00, (251, 207, 232)),
    ),
    rule="#4a2c22",
    muted="#a8a29e",
    info="#fdba74",
    info_alt="#f9a8d4",
    context_colors=("#fb923c", "#fbbf24", "#fde047", "#f43f5e", "#fdba74", "#d946ef", "#fda4af"),
    accent_soft="#fdba74",
    fg_secondary="#78716c",
    status_running="#fb923c",
)


def current_theme() -> Theme:
    return SUNSET
