from inventory import Stock, format_report, load_csv


def test_report_lists_items_in_name_order():
    stock = Stock()
    stock.add("pear", 10, 1.0)
    stock.add("apple", 10, 2.0)
    lines = format_report(stock).splitlines()
    assert lines[0].startswith("apple")
    assert lines[1].startswith("pear")


def test_report_mentions_low_stock():
    stock = Stock()
    stock.add("honey", 2, 6.5)
    assert "Low stock: honey" in format_report(stock)


def test_load_csv_reads_every_row(tmp_path):
    path = tmp_path / "stock.csv"
    path.write_text("name,quantity,unit_price\napple,4,0.5\npear,6,1.5\n", encoding="utf-8")
    stock = load_csv(path)
    assert stock.quantity("apple") == 4
    assert stock.quantity("pear") == 6
