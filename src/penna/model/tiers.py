"""Model tier constants and normalization helpers with zero heavy dependencies."""

from __future__ import annotations

MODEL_TIERS: tuple[str, ...] = ("tier1", "tier2")
_TIER_ALIASES: dict[str, str] = {
    "tier1": "tier1",
    "primary": "tier1",
    "tier2": "tier2",
    "fast": "tier2",
    "low": "tier2",
}


def parse_tier_hint(raw: object) -> str | None:
    """Parse a canonical or legacy tier name (`tier1`/`primary`, `tier2`/`fast`/`low`); None if not a tier."""
    key = str(raw or "").strip().lower()
    return _TIER_ALIASES.get(key)


def normalize_tier(raw: object) -> str:
    """Normalize any configured or legacy tier value to `tier1` or `tier2` (default `tier1`)."""
    return parse_tier_hint(raw) or "tier1"


__all__ = ["MODEL_TIERS", "normalize_tier", "parse_tier_hint"]
