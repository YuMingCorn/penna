"""Pure-Python 4-layer terminal React renderer for GIGA_Harness."""

from __future__ import annotations

from .cell import CellBuffer, FLAG_NONE, FLAG_TRAIL, FLAG_WIDE
from .components import (
    Box,
    DEFAULT_SPINNER_FRAMES,
    Dialog,
    GIGA_ASCII_LOGO,
    GIGA_BLUE,
    GIGA_LOGO,
    GigaHeader,
    ScrollBox,
    Spacer,
    Spinner,
    Text,
)
from .diff import Span, diff_buffers
from .layout import LayoutNode, LayoutStyle, Rect, compute_layout
from .react import (
    App,
    Component,
    Element,
    Fiber,
    HostComponent,
    Ref,
    Renderer,
    h,
    useCallback,
    useEffect,
    useMemo,
    useRef,
    useState,
)
from .style import DEFAULT_STYLE, Style, StylePool, parse_markup
from .term import KeyEvent, Writer, parse_keys
from .textwidth import char_width, slice_to_width, text_width

__all__ = [
    # Layer 1: Rasterizer
    "char_width",
    "text_width",
    "slice_to_width",
    "Style",
    "DEFAULT_STYLE",
    "StylePool",
    "parse_markup",
    "CellBuffer",
    "FLAG_NONE",
    "FLAG_WIDE",
    "FLAG_TRAIL",
    "Span",
    "diff_buffers",
    "Writer",
    "KeyEvent",
    "parse_keys",
    # Layer 2: Flexbox Layout
    "Rect",
    "LayoutStyle",
    "LayoutNode",
    "compute_layout",
    # Layer 3: React Reconciler
    "Element",
    "h",
    "HostComponent",
    "Component",
    "Ref",
    "Fiber",
    "useState",
    "useRef",
    "useMemo",
    "useCallback",
    "useEffect",
    "Renderer",
    "App",
    # Layer 4: Host Components
    "Box",
    "Text",
    "ScrollBox",
    "Spinner",
    "DEFAULT_SPINNER_FRAMES",
    "Dialog",
    "Spacer",
    "GigaHeader",
    "GIGA_BLUE",
    "GIGA_LOGO",
    "GIGA_ASCII_LOGO",
]
