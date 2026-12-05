import pytest

from inventory import Stock


def make_stock() -> Stock:
    stock = Stock()
    stock.add("apple", 3, 0.55)
    stock.add("pear", 2, 1.25)
    return stock


def test_add_merges_same_name():
    stock = make_stock()
    stock.add("apple", 2, 0.60)
    assert stock.quantity("apple") == 5


def test_add_rejects_non_positive_quantity():
    with pytest.raises(ValueError):
        make_stock().add("fig", 0, 1.0)


def test_remove_drops_empty_item():
    stock = make_stock()
    stock.remove("pear", 2)
    assert stock.quantity("pear") == 0
    assert [i.name for i in stock.items()] == ["apple"]


def test_remove_more_than_available_fails():
    with pytest.raises(ValueError):
        make_stock().remove("apple", 4)


def test_low_stock_uses_threshold():
    assert make_stock().low_stock(3) == ["pear"]


def test_total_value_keeps_cents():
    assert make_stock().total_value() == pytest.approx(4.15)
