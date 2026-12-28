import openpyxl
import pytest

from scout.collector import classes, trades

HEAD = ["Sr. No.", "Company name", "ISIN", "BSE Symbol", "BSE 6 month Avg", "NSE Symbol", "NSE 6 month Avg", "MSEI Symbol",
        "MSEI 6 month Avg", "Average of All Exchanges (Rs. Cr.)", "Categorization as per SEBI Circular dated Oct 6, 2017"]  # fmt: skip


def amfi(path, n=600, head=HEAD):
    """Built like the list of 30 June 2026: a title, a header, then one row for each company."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(
        ["Average Market Capitalization of listed companies during the six months ended 30 June 2026"]
    )
    sheet.append(head)
    for i in range(1, n + 1):
        code = f"S{i}" if i % 40 else None  # some are on BSE only
        size = "Large Cap" if i <= 100 else "Mid Cap" if i <= 250 else "Small Cap"
        sheet.append([i, f"Company {i}", f"INE{i:09d}", f"B{i}", 1, code, 1, "-", None, 1, size])
    book.save(path)
    return path


def test_reads_amfis_list(tmp_path):
    found = classes.read_amfi(amfi(tmp_path / "a.xlsx"))
    assert (found["S1"], found["S101"], found["S251"]) == ("Large", "Mid", "Small") and "S40" not in found


def test_refuses_what_is_not_the_list(tmp_path):
    (tmp_path / "x.xlsx").write_text("<html>")
    for path in (
        tmp_path / "x.xlsx",
        amfi(tmp_path / "b.xlsx", n=50),
        amfi(tmp_path / "c.xlsx", head=["a"] * 11),
    ):
        with pytest.raises(classes.ListProblem):
            classes.read_amfi(path)


def test_sector_and_size_are_joined(tmp_path):
    u, s = tmp_path / "u.csv", tmp_path / "s.csv"
    u.write_text(
        "Company Name,Industry,Symbol,Series,ISIN Code\nInfosys,Information Technology,INFY,EQ,X\nY,,YY,EQ,X\n"
    )
    classes.write_sizes({"INFY": "Large", "ZZ": "Small"}, s)
    assert classes.known(u, {"INFY", "YY"}, s) == [
        {"symbol": "INFY", "sector": "Information Technology", "size": "Large"}
    ]
    assert classes.known(u, {"INFY"}, tmp_path / "none.csv")[0]["size"] is None


def test_the_example_list_has_sectors():
    assert len(classes.sectors(classes.pathlib.Path("data/universe.csv"))) >= 25


BOOK = """symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time
INFY,INE009A01021,2025-03-03,NSE,EQ,EQ,buy,false,10.000000,1500.500000,123,9,2025-03-03T10:00:00
TATASTEEL-BE,INE081A01020,2025-04-03,NSE,EQ,BE,sell,false,5,150,124,9,2025-04-03T10:00:00
NIFTY25APRFUT,,2025-04-03,NSE,FO,,sell,false,50,23000,125,9,2025-04-03T10:00:00
"""


def test_reads_the_tradebook(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text(BOOK)
    a, b = trades.read(p)
    assert a == {
        "trade_id": "123",
        "symbol": "INFY",
        "day": "2025-03-03",
        "side": "buy",
        "quantity": 10,
        "price": 1500.5,
    }
    assert (b["symbol"], b["side"]) == ("TATASTEEL", "sell")


def test_explains_a_tradebook_that_cannot_be_used(tmp_path):
    p = tmp_path / "t.csv"
    for text, reason in (
        ("a,b\n1,2\n", "columns"),
        (BOOK.replace("2025-03-03,", "03/03/25,"), "line 2"),
        (BOOK.replace(",EQ,", ",MF,"), "no trades"),
    ):
        p.write_text(text)
        with pytest.raises(trades.TradebookProblem, match=reason):
            trades.read(p)
