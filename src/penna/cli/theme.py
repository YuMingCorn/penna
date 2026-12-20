from __future__ import annotations

from typing import NamedTuple

from penna.config.primitives import env_present, env_raw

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
    # 介面的細節色：輸入框上方的分隔線、次要的數字、提問的提示文字、狀態列的上下行 token（預設值就是 nebula 的顏色）
    rule: str = "#334155"
    muted: str = "#94a3b8"
    info: str = "#7dd3fc"
    info_alt: str = "#c084fc"
    context_colors: tuple[str, str, str, str, str, str, str] = (
        "#a78bfa", "#38bdf8", "#22d3ee", "#6366f1", "#67e8f9", "#ec4899", "#34d399",
    )
    accent_soft: str = "#7dd3fc"
    fg_secondary: str = "#64748b"
    status_running: str = "#38bdf8"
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


THEMES: dict[str, Theme] = {
    "nebula": Theme(
        name="nebula",
        label="冰青靛紫（預設）",
        accent="#38bdf8",
        brand_colors=("#67e8f9", "#38bdf8", "#6366f1", "#a855f7", "#ec4899"),
        highlight_fg="#67e8f9",
        highlight_bg="#1e3a5f",
        secondary="#a5b4fc",
        thinking_star="#a78bfa",
        echo_bar="#a855f7",
        vane_stops=(
            (0.00, (103, 232, 249)),
            (0.25, (56, 189, 248)),
            (0.55, (99, 102, 241)),
            (0.82, (168, 85, 247)),
            (1.00, (236, 72, 153)),
        ),
        highlight_stops=(
            (0.00, (240, 253, 255)),
            (0.32, (186, 230, 253)),
            (0.66, (199, 210, 254)),
            (1.00, (245, 208, 254)),
        ),
        shadow_stops=(
            (0.00, (2, 132, 199)),
            (0.35, (29, 78, 216)),
            (0.70, (67, 56, 202)),
            (1.00, (134, 25, 143)),
        ),
        rachis_stops=(
            (0.00, (255, 255, 255)),
            (0.45, (224, 242, 254)),
            (1.00, (221, 214, 254)),
        ),
        context_colors=("#a78bfa", "#38bdf8", "#22d3ee", "#6366f1", "#67e8f9", "#ec4899", "#34d399"),
        accent_soft="#7dd3fc",
        fg_secondary="#64748b",
        status_running="#38bdf8",
    ),
    "sunset": Theme(
        name="sunset",
        label="暖陽珊瑚",
        accent="#fb923c",
        brand_colors=("#fde047", "#fbbf24", "#fb923c", "#f43f5e", "#d946ef"),
        highlight_fg="#fde047",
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
    ),
    "forest": Theme(
        name="forest",
        label="森林薄荷",
        accent="#34d399",
        brand_colors=("#a7f3d0", "#34d399", "#14b8a6", "#38bdf8", "#818cf8"),
        highlight_fg="#6ee7b7",
        highlight_bg="#134e4a",
        secondary="#5eead4",
        thinking_star="#34d399",
        echo_bar="#14b8a6",
        vane_stops=(
            (0.00, (167, 243, 208)),
            (0.28, (52, 211, 153)),
            (0.58, (20, 184, 166)),
            (0.84, (14, 165, 233)),
            (1.00, (99, 102, 241)),
        ),
        highlight_stops=(
            (0.00, (236, 253, 245)),
            (0.35, (167, 243, 208)),
            (0.70, (153, 246, 228)),
            (1.00, (186, 230, 253)),
        ),
        shadow_stops=(
            (0.00, (5, 150, 105)),
            (0.35, (15, 118, 110)),
            (0.70, (3, 105, 161)),
            (1.00, (55, 48, 163)),
        ),
        rachis_stops=(
            (0.00, (255, 255, 255)),
            (0.45, (209, 250, 229)),
            (1.00, (186, 230, 253)),
        ),
        rule="#1e3a36",
        muted="#99b4ad",
        info="#6ee7b7",
        info_alt="#7dd3fc",
        context_colors=("#34d399", "#14b8a6", "#38bdf8", "#a7f3d0", "#5eead4", "#818cf8", "#6ee7b7"),
        accent_soft="#6ee7b7",
        fg_secondary="#5f746f",
        status_running="#34d399",
    ),
    "sakura": Theme(
        name="sakura",
        label="櫻粉流霞",
        accent="#f472b6",
        brand_colors=("#fbcfe8", "#f472b6", "#e879f9", "#c084fc", "#818cf8"),
        highlight_fg="#fbcfe8",
        highlight_bg="#501b42",
        secondary="#e9d5ff",
        thinking_star="#f472b6",
        echo_bar="#e879f9",
        vane_stops=(
            (0.00, (251, 207, 232)),
            (0.28, (244, 114, 182)),
            (0.58, (232, 121, 249)),
            (0.84, (192, 132, 252)),
            (1.00, (129, 140, 248)),
        ),
        highlight_stops=(
            (0.00, (253, 242, 248)),
            (0.35, (251, 207, 232)),
            (0.70, (245, 208, 254)),
            (1.00, (224, 231, 255)),
        ),
        shadow_stops=(
            (0.00, (190, 24, 93)),
            (0.35, (162, 28, 175)),
            (0.70, (126, 34, 206)),
            (1.00, (67, 56, 202)),
        ),
        rachis_stops=(
            (0.00, (255, 255, 255)),
            (0.45, (252, 231, 243)),
            (1.00, (233, 213, 255)),
        ),
        rule="#4a2741",
        muted="#b4a1b8",
        info="#f9a8d4",
        info_alt="#c4b5fd",
        context_colors=("#f472b6", "#e879f9", "#c084fc", "#818cf8", "#fbcfe8", "#f9a8d4", "#e9d5ff"),
        accent_soft="#f9a8d4",
        fg_secondary="#73687a",
        status_running="#f472b6",
    ),
}

DEFAULT_THEME = "nebula"

_active: Theme = THEMES[DEFAULT_THEME]


def current_theme() -> Theme:
    return _active


def set_theme(name: str) -> Theme:
    global _active
    key = name.strip().lower()
    if key not in THEMES:
        raise KeyError(name)
    _active = THEMES[key]
    return _active


def list_themes() -> list[Theme]:
    return list(THEMES.values())


def startup_theme(saved: str = "") -> Theme:
    """啟動時的主題：照設定來源的固定順序（PENNA_THEME 環境變數高於 ~/.penna/settings.json 的主題，/theme 寫的），
    不認得就用 nebula。"""
    from penna.config.sources import SourceInputs, resolve_settings
    from penna.context.config import SETTING_DEFS

    inputs = SourceInputs(real_env={"PENNA_THEME": env_raw("PENNA_THEME")} if env_present("PENNA_THEME") else {})
    found = resolve_settings(SETTING_DEFS, ["theme"], inputs, {"user": {"theme": saved}} if saved else {})["theme"]
    key = str(found.value or "").strip().lower()
    return set_theme(key if key in THEMES else DEFAULT_THEME)


startup_theme()         # 模組載入時就依來源順序選好主題（環境變數 PENNA_THEME 優先）；啟動流程之後還會再依設定檔解析一次
