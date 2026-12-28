"""The downloads against imitations of the three services. Nothing here goes to the internet."""

import json
from datetime import date

import httpx
import pytest

from scout.collector import downloads, fundamentals
from scout.collector.accounts import from_screen
from tests.unit.test_classes import amfi

TODAY = date(2027, 1, 4)


def statement(end, kind, sales, profit, **more):
    inc = {
        "TotalRevenue": sales,
        "NetIncome": profit,
        "OperatingIncome": profit * 1.5,
        "NetIncomeBeforeTaxes": profit * 1.4,
    }
    bal = {"TotalEquity": 1000, "TotalDebt": 250}
    return {
        "EndDate": end, "Type": kind,
        "stockFinancialMap": {k: [{"key": n, "value": str(v)} for n, v in d.items()] for k, d in (("INC", inc | more), ("BAL", bal))},
    }  # fmt: skip


def answer(symbol, **change):
    return {
        "companyName": f"{symbol} Ltd", "industry": "x", "companyProfile": {"exchangeCodeNse": symbol},
        "keyMetrics": {"priceandVolume": [{"key": "marketCap", "value": "5000"}],
                       "valuation": [{"key": "pPerEBasicExcludingExtraordinaryItemsTTM", "value": "21.5"}, {"key": "x", "value": None}]},
        "financials": [
            *(statement(f"{y}-03-31", "Annual", 1000 * 1.1 ** (y - 2022), 100 * 1.2 ** (y - 2022), InterestExpense=14) for y in range(2022, 2027)),
            statement("2025-09-30", "Interim", 200, 20), statement("2026-09-30", "Interim", 250, 30),
        ],
        "shareholding": [{"categoryName": "Promoter", "categories": [{"holdingDate": "2026-06-30", "percentage": "51.2"},
                                                                    {"holdingDate": "2026-09-30", "percentage": "50.1"}]}],
    } | change  # fmt: skip


class Scout:
    def __init__(self, *symbols):
        self.symbols, self.sent = symbols, {}

    def call(self, method, path, body=None):
        if method == "GET":
            return [{"symbol": s, "name": ""} for s in self.symbols]
        self.sent[path] = body
        return {"new": len(body), "stored": len(body)}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    (tmp_path / "universe.csv").write_text(
        "Company Name,Industry,Symbol\nA,Power,AAA\nB,Healthcare,BBB\nC,Power,CCC\n"
    )
    monkeypatch.setattr(downloads, "FOLDER", tmp_path / "dl")
    monkeypatch.setattr(downloads, "UNIVERSE", tmp_path / "universe.csv")
    monkeypatch.setattr(downloads.classes, "SIZES", tmp_path / "sizes.csv")
    return tmp_path


def client(handler):
    seen = []

    def handle(request):
        seen.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(handle), headers={"user-agent": downloads.AGENT}), seen


def accounts(scout, c, **kw):
    options = {"older_than": 30, "budget": 450, "sleep": lambda _: None} | kw
    return downloads.accounts(scout, c, "secret", TODAY, **options)


def test_figures_by_hand():
    d = fundamentals.read(answer("AAA"), "AAA")["data"]
    assert (d["Market Capitalization"], d["Price to Earning"], d["Promoter holding"]) == (5000, 21.5, 50.1)
    assert (d["Sales growth 3Years"], d["Profit growth 3Years"], d["Debt to equity"]) == (10, 20, 0.25)
    profit = 100 * 1.2**4
    assert d["Return on equity"] == round(profit / 10, 2) and d["Return on capital employed"] == round(
        profit * 1.5 / 12.5, 2
    )
    assert d["Interest Coverage Ratio"] == round((profit * 1.4 + 14) / 14, 2)
    assert (d["YOY Quarterly sales growth"], d["YOY Quarterly profit growth"]) == (25, 50)
    assert "Dividend yield" not in d  # not in the answer, so not in the file


def test_another_company_is_never_taken():
    with pytest.raises(fundamentals.NotThisCompany):
        fundamentals.read(answer("AAAPOWER"), "AAA")


def test_writes_the_file_that_the_importer_reads(folder):
    scout = Scout("AAA", "BBB", "CCC")
    c, seen = client(
        lambda r: httpx.Response(
            200, json=answer("AAA") if r.url.params["name"] == "AAA" else {"error": "Stock not found"}
        )
    )
    assert accounts(scout, c) == 0
    items, skipped = from_screen(folder / "dl" / "my-screen.csv")
    assert [i["symbol"] for i in items] == ["AAA"] and skipped == [] and items[0]["data"]["acc_pe"] == 21.5
    assert scout.sent["/accounts"] == items and len(seen) == 3
    assert {r.headers["x-api-key"] for r in seen} == {"secret"} and "secret" not in str(seen[0].url)
    assert accounts(scout, c) == 0 and len(seen) == 3  # nothing is asked twice within 30 days


def test_the_budget_of_the_month_holds_over_several_runs(folder):
    c, seen = client(lambda r: httpx.Response(200, json=answer(r.url.params["name"])))
    accounts(Scout("AAA", "BBB", "CCC"), c, budget=2)
    accounts(Scout("AAA", "BBB", "CCC"), c, budget=2)
    assert len(seen) == 2


@pytest.mark.parametrize(("status", "reason"), [(401, "key"), (429, "limit"), (500, "500"), (302, "302")])
def test_a_problem_of_the_service_stops_the_run_and_keeps_what_is_there(folder, status, reason, caplog):
    replies = iter([httpx.Response(200, json=answer("AAA"))])
    c, seen = client(
        lambda _: next(
            replies, httpx.Response(status, text="x", headers={"location": "https://other.example/"})
        )
    )
    scout = Scout("AAA", "BBB", "CCC")
    assert accounts(scout, c) == 1 and scout.sent["/accounts"][0]["symbol"] == "AAA"
    assert len(seen) == (4 if status == 429 else 2) and all(r.url.host == "stock.indianapi.in" for r in seen)


def test_answers_in_another_form_do_not_eat_the_budget(folder):
    c, seen = client(
        lambda r: httpx.Response(200, json={"companyProfile": {"exchangeCodeNse": r.url.params["name"]}})
    )
    (folder / "universe.csv").write_text("Symbol\n" + "\n".join(f"S{i}" for i in range(20)))
    assert accounts(Scout(*[f"S{i}" for i in range(20)]), c) == 1 and len(seen) == 3


FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><item><title>A</title>
<link>https://nsearchives.nseindia.in/corporate/a.pdf</link><description>AAA has informed the Exchange |SUBJECT: x</description>
<pubDate>03-Jan-2027 20:12:27</pubDate></item></channel></rss>"""


def test_announcements_are_asked_once_an_hour(folder):
    class Named(Scout):
        def call(self, method, path, body=None):
            return (
                [{"symbol": "AAA", "name": "Alpha"}] if method == "GET" else super().call(method, path, body)
            )

    scout = Named()
    c, seen = client(lambda _: httpx.Response(200, content=FEED.replace(b">A<", b">Alpha Limited<")))
    assert downloads.news(scout, c) == 0 and scout.sent["/news"][0]["symbol"] == "AAA"
    assert (folder / "dl" / "Online_announcements.xml").exists()
    assert downloads.news(scout, c) == 0 and len(seen) == 1
    assert seen[0].headers["user-agent"].startswith("stock-scout")


def test_a_refusal_is_said_and_not_worked_around(folder):
    c, seen = client(lambda _: httpx.Response(403))
    with pytest.raises(downloads.DownloadProblem, match="403"):
        downloads.news(Scout(), c)
    assert len(seen) == 1
    c, _ = client(lambda _: httpx.Response(200, content=b"<html>please enable cookies"))
    with pytest.raises(downloads.DownloadProblem, match="browser"):
        downloads.news(Scout(), c)


def test_the_newest_list_of_sizes_is_used(folder):
    content = amfi(folder / "source.xlsx").read_bytes()
    c, seen = client(
        lambda r: httpx.Response(200, content=content) if "30Jun2026" in r.url.path else httpx.Response(404)
    )
    (folder / "universe.csv").write_text("Industry,Symbol\nPower,S1\nPower,S300\n")
    scout = Scout("S1", "S300")
    assert downloads.sizes(scout, c, TODAY) == 0
    assert [x["size"] for x in scout.sent["/classes"]] == ["Large", "Small"]
    assert ["31Dec2026" in r.url.path for r in seen] == [True, True, False]
    downloads.sizes(scout, c, TODAY)
    assert len(seen) == 3  # December is asked again tomorrow, June never


def test_an_interrupted_file_is_not_left_behind(folder):
    memory = fundamentals.Memory(folder / "dl" / "accounts.json")
    memory.count(TODAY)
    assert json.loads((folder / "dl" / "accounts.json").read_text())["requests"] == {"2027-01": 1}
    (folder / "dl" / "accounts.json").write_text("{broken")
    assert fundamentals.Memory(folder / "dl" / "accounts.json").used(TODAY) == 0


def test_with_more_stocks_than_requests_each_month_adds_new_ones(folder):
    """Six stocks, two requests a month: the largest first, and nobody twice before all had their turn."""
    downloads.classes.write_sizes({f"S{i}": "Large" for i in range(6)}, downloads.classes.SIZES)
    (folder / "universe.csv").write_text("Symbol\nS5\n")
    scout = Scout(*[f"S{i}" for i in range(6)])
    c, seen = client(lambda r: httpx.Response(200, json=answer(r.url.params["name"])))
    for month in (1, 2, 3):
        downloads.accounts(
            scout, c, "k", date(2027, month, 4), older_than=None, budget=2, sleep=lambda _: None
        )
    assert [r.url.params["name"] for r in seen] == ["S5", "S0", "S1", "S2", "S3", "S4"]
    assert len(scout.sent["/accounts"]) == 6  # what was known before is still in the file
