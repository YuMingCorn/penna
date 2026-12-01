"""Layer 3: Pure-Python React-like reconciler with hooks, keyed diffing, and subtree blit cache."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .cell import CellBuffer
from .diff import Span, diff_buffers
from .layout import LayoutNode, LayoutStyle, MeasureFn, Rect, compute_layout
from .style import StylePool
from .term import KeyEvent, Writer


@dataclass(frozen=True, slots=True)
class Element:
    """Virtual UI element node."""

    type: Any
    props: dict[str, Any] = field(default_factory=dict)
    key: Any = None
    children: tuple[Any, ...] = ()


def _flatten_children(items: tuple[Any, ...]) -> tuple[Any, ...]:
    out: list[Any] = []
    for item in items:
        if item is None or item is False or item is True:
            continue
        if isinstance(item, (list, tuple)):
            out.extend(_flatten_children(tuple(item)))
        else:
            out.append(item)
    return tuple(out)


def h(type_: Any, props: dict[str, Any] | None = None, *children: Any) -> Element:
    """Create a virtual Element (hyperscript factory)."""
    p = dict(props) if props else {}
    key = p.pop("key", None)
    if not children and "children" in p:
        raw = p.pop("children")
        flat = _flatten_children(raw if isinstance(raw, (list, tuple)) else (raw,))
    else:
        flat = _flatten_children(children)
    return Element(type=type_, props=p, key=key, children=flat)


class HostComponent:
    """Protocol/base descriptor for Layer 4 host components (Box, Text, ScrollBox, etc.)."""

    name: str = "Host"

    def __init__(self, name: str = "Host") -> None:
        self.name = name

    def __call__(self, *children: Any, **props: Any) -> Element:
        return h(self, props, *children)

    def build_layout_style(self, props: dict[str, Any], children: tuple[Any, ...]) -> LayoutStyle:
        return LayoutStyle()

    def make_measure_fn(self, props: dict[str, Any], children: tuple[Any, ...]) -> MeasureFn | None:
        return None

    def paint(
        self,
        fiber: Fiber,
        buf: CellBuffer,
        style_pool: StylePool,
        paint_child: Callable[[Fiber, CellBuffer, int, int], None],
    ) -> None:
        for child in fiber.children:
            _paint_fiber_into(child, buf, style_pool, fiber.rect.x, fiber.rect.y, paint_child)

    def __repr__(self) -> str:
        return f"<HostComponent {self.name}>"


class Component:
    """Base class for stateful class components."""

    def __init__(self, props: dict[str, Any] | None = None) -> None:
        self.props: dict[str, Any] = props or {}
        self.state: dict[str, Any] = {}
        self._fiber: Fiber | None = None

    def set_state(self, updater: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        patch = updater(self.state) if callable(updater) else updater
        if not patch:
            return
        changed = False
        for k, v in patch.items():
            if self.state.get(k) != v or k not in self.state:
                self.state[k] = v
                changed = True
        if changed and self._fiber is not None:
            self._fiber.invalidate()

    def render(self) -> Element | None:
        return None


@dataclass(slots=True)
class Ref:
    """Mutable reference container returned by useRef."""

    current: Any = None


@dataclass(slots=True)
class _EffectHook:
    deps: tuple[Any, ...] | None
    effect: Callable[[], Callable[[], None] | None]
    cleanup: Callable[[], None] | None = None
    pending: bool = True


# Active render context for hooks
_CURRENT_FIBER: Fiber | None = None
_HOOK_INDEX: int = 0


def _require_fiber(hook_name: str) -> tuple[Fiber, int]:
    global _HOOK_INDEX
    if _CURRENT_FIBER is None:
        raise RuntimeError(f"{hook_name}() may only be called inside a functional component render")
    idx = _HOOK_INDEX
    _HOOK_INDEX += 1
    return _CURRENT_FIBER, idx


def useState(initial: Any) -> tuple[Any, Callable[[Any], None]]:
    """Stateful hook returning (value, set_value)."""
    fiber, idx = _require_fiber("useState")
    if idx >= len(fiber.hooks):
        val = initial() if callable(initial) else initial
        fiber.hooks.append(val)

    def setter(next_val: Any) -> None:
        cur = fiber.hooks[idx]
        resolved = next_val(cur) if callable(next_val) else next_val
        if resolved != cur:
            fiber.hooks[idx] = resolved
            fiber.invalidate()

    return fiber.hooks[idx], setter


def useRef(initial: Any = None) -> Ref:
    """Mutable ref hook persisted across renders without triggering re-renders."""
    fiber, idx = _require_fiber("useRef")
    if idx >= len(fiber.hooks):
        fiber.hooks.append(Ref(current=initial))
    return fiber.hooks[idx]


def useMemo(factory: Callable[[], Any], deps: list[Any] | tuple[Any, ...] | None = None) -> Any:
    """Memoize a computed value until deps change."""
    fiber, idx = _require_fiber("useMemo")
    dep_tuple = None if deps is None else tuple(deps)
    if idx >= len(fiber.hooks):
        val = factory()
        fiber.hooks.append((dep_tuple, val))
        return val
    prev_deps, prev_val = fiber.hooks[idx]
    if dep_tuple is None or prev_deps != dep_tuple:
        val = factory()
        fiber.hooks[idx] = (dep_tuple, val)
        return val
    return prev_val


def useCallback(fn: Callable[..., Any], deps: list[Any] | tuple[Any, ...] | None = None) -> Callable[..., Any]:
    """Memoize a callback function until deps change."""
    return useMemo(lambda: fn, deps)


def useEffect(
    effect: Callable[[], Callable[[], None] | None],
    deps: list[Any] | tuple[Any, ...] | None = None,
) -> None:
    """Register a side-effect (with optional cleanup) that runs after commit."""
    fiber, idx = _require_fiber("useEffect")
    dep_tuple = None if deps is None else tuple(deps)
    if idx >= len(fiber.hooks):
        rec = _EffectHook(deps=dep_tuple, effect=effect, cleanup=None, pending=True)
        fiber.hooks.append(rec)
    else:
        rec = fiber.hooks[idx]
        if dep_tuple is None or rec.deps != dep_tuple:
            rec.deps = dep_tuple
            rec.effect = effect
            rec.pending = True


def _freeze(val: Any) -> Any:
    """Convert nested dicts/lists into hashable/comparable fingerprint tokens."""
    if isinstance(val, (str, int, float, bool, bytes, type(None))):
        return val
    if isinstance(val, tuple):
        return tuple(_freeze(x) for x in val)
    if isinstance(val, list):
        return ("__list__", tuple(_freeze(x) for x in val))
    if isinstance(val, dict):
        return ("__dict__", tuple(sorted((str(k), _freeze(v)) for k, v in val.items())))
    if isinstance(val, Element):
        return ("__el__", val.type, val.key, _freeze(val.props), _freeze(val.children))
    return val


class Fiber:
    """Persistent instance node in the reconciled UI tree."""

    __slots__ = (
        "type",
        "key",
        "props",
        "raw_children",
        "parent",
        "children",
        "hooks",
        "instance",
        "layout_node",
        "dirty",
        "subtree_dirty",
        "cached_buffer",
        "cached_fingerprint",
        "cached_size",
        "paint_count",
        "blit_count",
        "_renderer",
    )

    def __init__(self, element: Element, parent: Fiber | None = None, renderer: Renderer | None = None) -> None:
        self.type = element.type
        self.key = element.key
        self.props = dict(element.props)
        self.raw_children = element.children
        self.parent = parent
        self.children: list[Fiber] = []
        self.hooks: list[Any] = []
        self.instance: Component | None = None
        self.layout_node: LayoutNode | None = None
        self.dirty: bool = True
        self.subtree_dirty: bool = True
        self.cached_buffer: CellBuffer | None = None
        self.cached_fingerprint: Any = None
        self.cached_size: tuple[int, int] | None = None
        self.paint_count: int = 0
        self.blit_count: int = 0
        self._renderer = renderer

    @property
    def rect(self) -> Rect:
        if self.layout_node is not None:
            return self.layout_node.rect
        if self.children:
            return self.children[0].rect
        return Rect(0, 0, 0, 0)

    def invalidate(self) -> None:
        """Mark this fiber dirty and propagate subtree_dirty + cache invalidation upward."""
        self.dirty = True
        self.subtree_dirty = True
        self.cached_buffer = None
        if self.layout_node is not None:
            self.layout_node.mark_dirty()
        cur = self.parent
        while cur is not None:
            cur.subtree_dirty = True
            cur.cached_buffer = None
            if cur.layout_node is not None:
                cur.layout_node.mark_dirty()
            cur = cur.parent
        if self._renderer is not None:
            self._renderer._needs_render = True

    def unmount(self) -> None:
        """Recursively run all useEffect cleanups and release cached buffers."""
        for child in self.children:
            child.unmount()
        for hook in self.hooks:
            if isinstance(hook, _EffectHook) and hook.cleanup is not None:
                try:
                    hook.cleanup()
                finally:
                    hook.cleanup = None
        self.cached_buffer = None
        self.children.clear()


def _is_component_class(t: Any) -> bool:
    return isinstance(t, type) and issubclass(t, Component)


def _normalize_element(item: Any) -> Element | None:
    if item is None or item is False or item is True:
        return None
    if isinstance(item, Element):
        return item
    return None


def _reconcile_children(parent: Fiber, new_elements: list[Element], renderer: Renderer) -> list[Fiber]:
    """Same-level keyed reconciliation preserving fiber state and unmounting removed fibers."""
    old_by_key: dict[Any, Fiber] = {}
    old_unkeyed: list[Fiber] = []

    for old in parent.children:
        if old.key is not None:
            old_by_key[old.key] = old
        else:
            old_unkeyed.append(old)

    used_fibers: set[int] = set()
    next_children: list[Fiber] = []
    unkeyed_idx = 0

    for el in new_elements:
        matched: Fiber | None = None
        if el.key is not None:
            cand = old_by_key.get(el.key)
            if cand is not None and cand.type == el.type and id(cand) not in used_fibers:
                matched = cand
        else:
            while unkeyed_idx < len(old_unkeyed):
                cand = old_unkeyed[unkeyed_idx]
                unkeyed_idx += 1
                if cand.type == el.type and id(cand) not in used_fibers:
                    matched = cand
                    break

        if matched is not None:
            used_fibers.add(id(matched))
            matched.parent = parent
            matched._renderer = renderer
            props_changed = matched.props != el.props or matched.raw_children != el.children
            if props_changed:
                matched.props = dict(el.props)
                matched.raw_children = el.children
                matched.dirty = True
                matched.subtree_dirty = True
                matched.cached_buffer = None
            _reconcile_fiber(matched, renderer)
            next_children.append(matched)
        else:
            child_fiber = Fiber(el, parent=parent, renderer=renderer)
            _reconcile_fiber(child_fiber, renderer)
            next_children.append(child_fiber)

    # Unmount any old fibers that were not reused
    for old in parent.children:
        if id(old) not in used_fibers:
            old.unmount()

    parent.children = next_children
    return next_children


def _reconcile_fiber(fiber: Fiber, renderer: Renderer) -> None:
    """Reconcile a single fiber (HostComponent, class Component, or functional component)."""
    global _CURRENT_FIBER, _HOOK_INDEX

    if not fiber.dirty and not fiber.subtree_dirty:
        return

    t = fiber.type

    if isinstance(t, HostComponent):
        if fiber.dirty or fiber.layout_node is None:
            style = t.build_layout_style(fiber.props, fiber.raw_children)
            measure_fn = t.make_measure_fn(fiber.props, fiber.raw_children)
            if fiber.layout_node is None:
                fiber.layout_node = LayoutNode(style=style, measure_fn=measure_fn)
            else:
                fiber.layout_node.style = style
                fiber.layout_node.measure_fn = measure_fn
                fiber.layout_node.mark_dirty()

        child_elements = [el for c in fiber.raw_children if (el := _normalize_element(c)) is not None]
        if fiber.dirty or fiber.subtree_dirty:
            _reconcile_children(fiber, child_elements, renderer)
            # Rebuild layout_node.children from reconciled child fibers
            assert fiber.layout_node is not None
            new_layout_children = _collect_layout_nodes(fiber.children)
            if fiber.layout_node.children != new_layout_children:
                fiber.layout_node.children = new_layout_children
                fiber.layout_node.mark_dirty()

        fiber.dirty = False
        return

    # Composite component (class or function)
    if fiber.dirty:
        render_props = dict(fiber.props)
        if fiber.raw_children:
            render_props["children"] = fiber.raw_children

        if _is_component_class(t):
            if fiber.instance is None:
                inst = t(render_props)
                inst._fiber = fiber
                fiber.instance = inst
            else:
                fiber.instance.props = render_props
            rendered = fiber.instance.render()
        elif callable(t):
            prev_fiber = _CURRENT_FIBER
            prev_idx = _HOOK_INDEX
            _CURRENT_FIBER = fiber
            _HOOK_INDEX = 0
            try:
                rendered = t(render_props)
            finally:
                _CURRENT_FIBER = prev_fiber
                _HOOK_INDEX = prev_idx
        else:
            raise TypeError(f"Unsupported element type: {t!r}")

        child_elements = [rendered] if isinstance(rendered, Element) else []
        _reconcile_children(fiber, child_elements, renderer)
        fiber.dirty = False
    else:
        # Not dirty itself, but a descendant is dirty: descend into existing children
        for child in fiber.children:
            if child.dirty or child.subtree_dirty:
                _reconcile_fiber(child, renderer)


def _collect_layout_nodes(fibers: list[Fiber]) -> list[LayoutNode]:
    nodes: list[LayoutNode] = []
    for f in fibers:
        if f.layout_node is not None:
            nodes.append(f.layout_node)
        else:
            nodes.extend(_collect_layout_nodes(f.children))
    return nodes


def _compute_fingerprint(fiber: Fiber) -> Any:
    """Compute a structural fingerprint for subtree blit caching."""
    child_fps = tuple(_compute_fingerprint(c) for c in fiber.children)
    if isinstance(fiber.type, HostComponent):
        r = fiber.rect
        return (
            fiber.type.name,
            _freeze(fiber.props),
            _freeze(tuple(c for c in fiber.raw_children if not isinstance(c, Element))),
            (r.width, r.height),
            child_fps,
        )
    return (fiber.type, child_fps)


def _paint_fiber_into(
    fiber: Fiber,
    target_buf: CellBuffer,
    style_pool: StylePool,
    origin_x: int,
    origin_y: int,
    paint_child_cb: Callable[[Fiber, CellBuffer, int, int], None] | None = None,
) -> None:
    """Paint fiber into target_buf, reusing cached_buffer via blit when unchanged."""
    if not isinstance(fiber.type, HostComponent):
        for child in fiber.children:
            _paint_fiber_into(child, target_buf, style_pool, origin_x, origin_y)
        fiber.subtree_dirty = False
        return

    r = fiber.rect
    if r.width <= 0 or r.height <= 0:
        fiber.subtree_dirty = False
        return

    dst_x = r.x - origin_x
    dst_y = r.y - origin_y
    fp = _compute_fingerprint(fiber)
    size = (r.width, r.height)

    if (
        not fiber.subtree_dirty
        and fiber.cached_buffer is not None
        and fiber.cached_size == size
        and fiber.cached_fingerprint == fp
    ):
        target_buf.blit(fiber.cached_buffer, dst_x, dst_y)
        fiber.blit_count += 1
        return

    local_buf = CellBuffer(r.width, r.height, style_pool=style_pool)

    def _paint_child(child: Fiber, dest: CellBuffer, ox: int, oy: int) -> None:
        _paint_fiber_into(child, dest, style_pool, ox, oy)

    fiber.type.paint(fiber, local_buf, style_pool, _paint_child)
    fiber.cached_buffer = local_buf
    fiber.cached_fingerprint = fp
    fiber.cached_size = size
    fiber.subtree_dirty = False
    fiber.paint_count += 1
    target_buf.blit(local_buf, dst_x, dst_y)


def _flush_effects(fiber: Fiber) -> None:
    """Run pending useEffect hooks post-commit (cleaning up previous runs first)."""
    for child in fiber.children:
        _flush_effects(child)
    for hook in fiber.hooks:
        if isinstance(hook, _EffectHook) and hook.pending:
            hook.pending = False
            if hook.cleanup is not None:
                hook.cleanup()
                hook.cleanup = None
            res = hook.effect()
            hook.cleanup = res if callable(res) else None


class Renderer:
    """Ties reconciler, Flexbox layout, double-buffered CellBuffer, diff, and ANSI Writer."""

    def __init__(
        self,
        width: int = 80,
        height: int = 24,
        stream: Any = None,
        enable_scroll_opt: bool = True,
    ) -> None:
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.style_pool = StylePool()
        self.writer = Writer(self.style_pool, stream=stream, enable_scroll_opt=enable_scroll_opt)
        self.prev_buffer: CellBuffer | None = None
        self.curr_buffer: CellBuffer = CellBuffer(self.width, self.height, style_pool=self.style_pool)
        self.root_fiber: Fiber | None = None
        self._root_element: Element | None = None
        self._needs_render: bool = True
        self.last_spans: list[Span] = []

    def mount(self, element: Element) -> str:
        """Mount a root element and perform the initial full render."""
        if self.root_fiber is not None:
            self.root_fiber.unmount()
        self._root_element = element
        self.root_fiber = Fiber(element, parent=None, renderer=self)
        self.prev_buffer = None
        return self.render()

    def render(self, element: Element | None = None) -> str:
        """Reconcile, compute layout, paint with subtree blit, diff, and flush ANSI output."""
        if element is not None:
            self._root_element = element
            if self.root_fiber is None or self.root_fiber.type != element.type:
                return self.mount(element)
            if self.root_fiber.props != element.props or self.root_fiber.raw_children != element.children:
                self.root_fiber.props = dict(element.props)
                self.root_fiber.raw_children = element.children
                self.root_fiber.invalidate()

        if self.root_fiber is None:
            return ""

        _reconcile_fiber(self.root_fiber, self)

        # Find root LayoutNode (either root_fiber itself or first host child)
        layout_nodes = _collect_layout_nodes([self.root_fiber])
        if layout_nodes:
            compute_layout(layout_nodes[0], self.width, self.height)

        next_buf = CellBuffer(self.width, self.height, style_pool=self.style_pool)
        _paint_fiber_into(self.root_fiber, next_buf, self.style_pool, 0, 0)

        spans = diff_buffers(self.prev_buffer, next_buf)
        self.last_spans = spans
        ansi = self.writer.flush(spans, prev=self.prev_buffer, curr=next_buf)

        self.prev_buffer = next_buf
        self.curr_buffer = next_buf
        self._needs_render = False

        _flush_effects(self.root_fiber)
        return ansi

    def resize(self, width: int, height: int) -> str:
        """Resize the viewport, invalidate root layout, and re-render."""
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.prev_buffer = None
        if self.root_fiber is not None:
            self.root_fiber.invalidate()
            return self.render()
        return ""

    def unmount(self) -> None:
        """Unmount the component tree and execute all effect cleanups."""
        if self.root_fiber is not None:
            self.root_fiber.unmount()
            self.root_fiber = None
        self._root_element = None

    def to_plain_text(self) -> str:
        """Return plain text snapshot of the current rendered frame."""
        return self.curr_buffer.to_plain_text()


class App:
    """High-level interactive TUI application wrapper around Renderer."""

    def __init__(
        self,
        root_component: Any,
        props: dict[str, Any] | None = None,
        width: int = 80,
        height: int = 24,
        stream: Any = None,
        on_key: Callable[[KeyEvent], None] | None = None,
    ) -> None:
        self.root_component = root_component
        self.props = dict(props) if props else {}
        self.renderer = Renderer(width=width, height=height, stream=stream)
        self.on_key = on_key
        self.running = False

    def start(self) -> str:
        """Mount the root component and render the first frame."""
        self.running = True
        return self.renderer.mount(h(self.root_component, self.props))

    def tick(self) -> str:
        """Re-render if state or props changed."""
        return self.renderer.render()

    def dispatch_key(self, event: KeyEvent) -> str:
        """Dispatch a KeyEvent to the handler and re-render if needed."""
        if event.ctrl and event.key in ("c", "d"):
            self.running = False
        if self.on_key is not None:
            self.on_key(event)
        if self.renderer._needs_render:
            return self.renderer.render()
        return ""

    def stop(self) -> None:
        self.running = False
        self.renderer.unmount()
