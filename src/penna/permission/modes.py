MODES = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")
MODE_ALIASES = {"bypass": "bypassPermissions"}
UNPROMPTED_MODES = ("bypassPermissions", "dontAsk", "auto")


def normalize_mode(mode: str) -> str:
    mode = MODE_ALIASES.get(mode, mode)
    if mode not in MODES:
        raise ValueError(f"unknown permission mode {mode!r}; choose from {', '.join(MODES)}")
    return mode
