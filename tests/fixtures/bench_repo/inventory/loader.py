"""Load a stock from a CSV file with the columns name, quantity, unit_price."""

from __future__ import annotations

import csv
from pathlib import Path

from .stock import Stock


def load_csv(path: str | Path) -> Stock:
    stock = Stock()
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            stock.add(row["name"].strip(), int(row["quantity"]), float(row["unit_price"]))
    return stock
