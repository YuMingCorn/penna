"""Compatibility re-exports for permission rules (canonical module: penna.config.rules)."""

from __future__ import annotations

from penna.config.rules import RULE_RX, Rule, parse_rule

__all__ = ["RULE_RX", "Rule", "parse_rule"]
