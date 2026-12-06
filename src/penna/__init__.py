__version__ = "0.0.231"

__all__ = ["__version__", "Agent", "Event", "PermissionResult", "query"]

_LAZY = {"Event": "runtime.events", "Agent": "runtime.agent", "PermissionResult": "runtime.loop",
         "query": "runtime.loop"}


def __getattr__(name: str):
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f".{_LAZY[name]}", __name__), name)
