"""A plain-text stock report."""

from __future__ import annotations

from .stock import Stock


def format_report(stock: Stock, low_threshold: int = 5) -> str:
    lines = [f"{i.name:<10}{i.quantity:>5}  {i.unit_price:>6.2f}" for i in stock.items()]
    lines.append(f"Total value: {stock.total_value():.2f}")
    low = stock.low_stock(low_threshold)
    if low:
        lines.append("Low stock: " + ", ".join(low))
    return "\n".join(lines)
