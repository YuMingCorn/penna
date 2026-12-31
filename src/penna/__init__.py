"""Top-level Penna package exposing core agent entrypoints and lazy public exports."""

__version__ = "0.15.0"

__all__ = ["Agent", "Event", "OutputSchema", "PermissionResult", "__version__", "query"]

_LAZY = {"Event": "utils.events", "Agent": "runtime.agent", "OutputSchema": "model.structured",
         "PermissionResult": "runtime.core.loop", "query": "runtime.core.loop"}


def __getattr__(name: str) -> object:
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f".{_LAZY[name]}", __name__), name)
