import openpyxl
import pytest

from scout.collector.accounts import FileProblem, from_company, from_screen, growth
from scout.common.contracts import Accounts

HEAD = "Name,BSE Code,NSE Code,Industry,Current Price,Price to Earning,Return on capital employed,Debt to equity,Graham Number"


def test_a_screen_with_many_companies(tmp_path):
    path = tmp_path / "screen.csv"
    path.write_text(
        f'\ufeff{HEAD}\nInfosys,500209,INFY,IT,1080,"1,024.5",37.5,0.1,900\nOnly BSE,1,,X,1,2,3,4,5\nNo figures,2,EMPTY,X,1,,,,\n',
        encoding="utf-8",
    )
    items, skipped = from_screen(path)
    assert items == [
        {
            "symbol": "INFY",
            "source": "screen.csv",
            "data": {"acc_pe": 1024.5, "acc_roce_pct": 37.5, "acc_debt_to_equity": 0.1},
        }
    ]
    assert skipped == ["Graham Number"]
    Accounts(**items[0])


@pytest.mark.parametrize(
    ("text", "reason"), [("a,b\n1,2\n", "NSE Code"), ("NSE Code,Graham Number\nA,1\n", "Edit columns")]
)
def test_another_file_is_explained(tmp_path, text, reason):
    (tmp_path / "x.csv").write_text(text)
    with pytest.raises(FileProblem, match=reason):
        from_screen(tmp_path / "x.csv")


def company(tmp_path, sheet="Data Sheet", **change):
    rows = {
        "COMPANY NAME": ["TEST LTD"], "META": [], "Market Capitalization": [2000], "PROFIT & LOSS": [],
        "Report Date": ["Mar-23", "Mar-24", "Mar-25", "Mar-26"], "Sales": [100, 110, 121, 133.1], "Interest": [5, 5, 5, 10],
        "Profit before tax": [20, 25, 30, 140], "Net profit": [50, 60, 80, 100], "Quarters": [], "sales": [1, 1, 1, 1],
        "BALANCE SHEET": [], "Equity Share Capital": [50, 50, 50, 50], "Reserves": [350, 380, 400, 450], "Borrowings": [100, 100, 100, 250],
    }  # fmt: skip
    book = openpyxl.Workbook()
    book.active.title = sheet
    for name, values in (rows | change).items():
        book.active.append([name, *values])
    book.save(tmp_path / "Test.xlsx")
    return tmp_path / "Test.xlsx"


def test_the_file_of_one_company(tmp_path):
    a = from_company(company(tmp_path), "test")
    assert a["symbol"] == "TEST" and a["data"] == {
        "acc_market_cap_cr": 2000, "acc_pe": 20, "acc_sales_growth_3y_pct": 10, "acc_profit_growth_3y_pct": 25.99,
        "acc_debt_to_equity": 0.5, "acc_roe_pct": 20, "acc_roce_pct": 20, "acc_interest_cover": 15,
    }  # fmt: skip
    Accounts(**a)


def test_a_loss_gives_no_price_to_profit_and_no_growth(tmp_path):
    data = from_company(company(tmp_path, **{"Net profit": [50, 60, 80, -10]}), "T")["data"]
    assert "acc_pe" not in data and "acc_profit_growth_3y_pct" not in data and data["acc_roe_pct"] == -2


def test_a_workbook_of_something_else(tmp_path):
    with pytest.raises(FileProblem, match="Data Sheet"):
        from_company(company(tmp_path, sheet="Budget"), "T")


def test_growth_needs_enough_years():
    assert growth([1, 2], 3) is None and growth([100, 0, 0, 800], 3) == pytest.approx(100)
