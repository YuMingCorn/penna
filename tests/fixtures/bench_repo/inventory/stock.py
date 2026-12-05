"""Stock levels for a small shop."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Item:
    name: str
    quantity: int
    unit_price: float


class Stock:
    """A set of items, each with a quantity and a unit price."""

    def __init__(self) -> None:
        self._items: dict[str, Item] = {}

    def add(self, name: str, quantity: int, unit_price: float) -> None:
        """Add stock. A name that is already known gets more units and the newest price."""
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        item = self._items.get(name)
        if item is None:
            self._items[name] = Item(name, quantity, unit_price)
        else:
            item.quantity += quantity
            item.unit_price = unit_price

    def remove(self, name: str, quantity: int) -> None:
        """Take units out of stock. An item that reaches zero is dropped."""
        item = self._items.get(name)
        if item is None:
            raise KeyError(name)
        if quantity > item.quantity:
            raise ValueError(f"only {item.quantity} of {name} in stock")
        item.quantity -= quantity
        if item.quantity == 0:
            del self._items[name]

    def quantity(self, name: str) -> int:
        item = self._items.get(name)
        return item.quantity if item else 0

    def items(self) -> list[Item]:
        return sorted(self._items.values(), key=lambda i: i.name)

    def total_value(self) -> float:
        """Value of everything in stock: quantity times unit price, summed."""
        return round(sum(i.quantity * i.unit_price for i in self._items.values()))

    def low_stock(self, threshold: int = 5) -> list[str]:
        """Names of items with fewer than `threshold` units."""
        return sorted(i.name for i in self._items.values() if i.quantity < threshold)
