"""TUI 配色主題表（純視覺層，不影響任何執行邏輯）。

預設為 nebula（冰青 → 天藍 → 靛紫 → 玫粉），與羽毛筆圖示同色系。
可透過環境變數 PENNA_THEME 或斜線指令 /theme 在執行期間切換。

這個模組只用標準函式庫：全螢幕在第一幀之前就要讀主色（cli/screen.py），而 cli/render.py 一匯入就載入 Rich。
不要在這裡匯入 penna 的其他模組或 Rich（tests/test_screen_startup.py 會檢查）。
各處要主色就在畫的時候呼叫 current_theme().accent，不要在模組頂層存起來，否則 /theme 切換後會停在舊顏色。
"""

from __future__ import annotations

import os
from typing import NamedTuple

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
    ),
}

DEFAULT_THEME = "nebula"

_active: Theme = THEMES.get(os.environ.get("PENNA_THEME", "").strip().lower(), THEMES[DEFAULT_THEME])


def current_theme() -> Theme:
    return _active


def set_theme(name: str) -> Theme:
    """換成名為 name 的主題（不分大小寫）；沒有這個主題就丟 KeyError，目前的主題不變。"""
    global _active
    key = name.strip().lower()
    if key not in THEMES:
        raise KeyError(name)
    _active = THEMES[key]
    return _active


def list_themes() -> list[Theme]:
    return list(THEMES.values())
