"""Inventory demo: stock levels, a CSV loader and a text report."""

from .loader import load_csv
from .report import format_report
from .stock import Item, Stock

__all__ = ["Item", "Stock", "format_report", "load_csv"]
