"""Company accounts from IndianAPI (https://indianapi.in), written in the form of a Screener.in export.

Screener.in has no interface for programs and exports whole screens only in its paid plan, so this uses a
service that is made for programs and has a free plan of 500 requests a month. One stock is one request.

The figures come from two places: ready-made ratios, and yearly statements from which the rest is
calculated. A figure that is not there stays empty. It is never estimated.
"""

import csv
import json
import pathlib
import time
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any

import httpx

from scout.collector.accounts import growth, number

URL = "https://stock.indianapi.in/stock"
PAUSE = 1.2  # seconds between two requests
COLUMNS = (  # as Screener.in calls them, so that scripts/import.sh accounts reads the file unchanged
    "Market Capitalization", "Price to Earning", "Return on equity", "Return on capital employed",
    "Debt to equity", "Interest Coverage Ratio", "Sales growth 3Years", "Profit growth 3Years",
    "YOY Quarterly sales growth", "YOY Quarterly profit growth", "Dividend yield", "Promoter holding",
)  # fmt: skip
RATIOS = {
    "Market Capitalization": ("marketCap",),
    "Price to Earning": (
        "pPerEBasicExcludingExtraordinaryItemsTTM",
        "pPerEIncludingExtraordinaryItemsTTM",
        "pPerEExcludingExtraordinaryItemsMostRecentFiscalYear",
    ),
    "Dividend yield": ("currentDividendYieldCommonStockPrimaryIssueLTM",),
}


class ServiceProblem(Exception):
    """The service cannot be used now. Further requests would fail as well."""


class NotThisCompany(Exception):
    """The service searches by name and found another company, or none."""


class IndianApi:
    def __init__(self, client: httpx.Client, key: str, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client, self.key, self.sleep, self.asked = client, key, sleep, False

    def stock(self, symbol: str) -> dict[str, Any]:
        for wait in (20, 60, None):
            if self.asked:
                self.sleep(PAUSE)
            self.asked = True
            try:
                # No redirects: the key must not travel to another address.
                r = self.client.get(
                    URL, params={"name": symbol}, headers={"x-api-key": self.key}, follow_redirects=False
                )
            except httpx.HTTPError as exc:
                raise ServiceProblem(f"indianapi.in is not reachable ({type(exc).__name__})") from None
            if r.status_code in (429, 503) and wait:
                self.sleep(wait)
                continue
            break
        if r.status_code in (400, 401, 403):
            raise ServiceProblem("indianapi.in does not accept the key. Check INDIANAPI_KEY in .env")
        if r.status_code == 429:
            raise ServiceProblem("indianapi.in says that the limit of your plan is reached")
        if r.status_code == 404 and "endpoint" not in r.text.lower():
            raise NotThisCompany("not found")
        if r.status_code != 200:
            raise ServiceProblem(f"indianapi.in answered {r.status_code}")
        try:
            body = r.json()
        except ValueError:
            raise ServiceProblem("indianapi.in sent something else than JSON") from None
        if not isinstance(body, dict) or body.get("error"):
            raise NotThisCompany(str(body.get("error") if isinstance(body, dict) else "no answer")[:100])
        return body


def flat(items: Any) -> dict[str, float]:
    """[{"key": "marketCap", "value": "123"}, …] as a dictionary, without what is not a number."""
    if not isinstance(items, list):
        return {}
    pairs = ((i.get("key"), number(i.get("value"))) for i in items if isinstance(i, dict))
    return {str(k): v for k, v in pairs if k and v is not None and v == v}


def statements(body: dict[str, Any], kind: str) -> list[tuple[str, dict[str, float]]]:
    """The yearly or quarterly statements, oldest first, each as one dictionary."""
    found = {}
    for s in body.get("financials") or []:
        if isinstance(s, dict) and str(s.get("Type", "")).lower() == kind and s.get("EndDate"):
            parts = s.get("stockFinancialMap") or {}
            found[str(s["EndDate"])[:10]] = flat(parts.get("BAL")) | flat(parts.get("INC"))
    return sorted(found.items())


def first(values: dict[str, float], *names: str) -> float | None:
    return next((values[n] for n in names if n in values), None)


def promoters(body: dict[str, Any]) -> float | None:
    """The latest percentage in the group “Promoter” of the shareholding."""
    for group in body.get("shareholding") or []:
        if (
            isinstance(group, dict)
            and "promoter" in str(group.get("categoryName") or group.get("displayName")).lower()
        ):
            dated = [c for c in group.get("categories") or [] if isinstance(c, dict) and c.get("holdingDate")]
            if dated:
                return number(max(dated, key=lambda c: str(c["holdingDate"])).get("percentage"))
    return None


def change(new: float | None, old: float | None) -> float | None:
    """Undefined if the older value is a loss, because a percentage would then mean nothing."""
    return (new / old - 1) * 100 if new is not None and old is not None and old > 0 else None


def read(body: dict[str, Any], symbol: str) -> dict[str, Any]:
    profile = body.get("companyProfile") or {}
    code = str(profile.get("exchangeCodeNse") or "").strip().upper()
    if code != symbol:
        raise NotThisCompany(f"the service answered with {code or 'a company without an NSE symbol'}")
    ratios: dict[str, float] = {}
    for group in (body.get("keyMetrics") or {}).values():
        ratios |= flat(group)
    figures: dict[str, float | None] = {name: first(ratios, *keys) for name, keys in RATIOS.items()}

    years = [v for _, v in statements(body, "annual")]
    if years:
        sales = [first(y, "TotalRevenue", "Revenue") for y in years]
        profit = [first(y, "NetIncome") for y in years]
        figures["Sales growth 3Years"] = growth(sales, 3)
        figures["Profit growth 3Years"] = growth(profit, 3)
        y = years[-1]
        own, debt = first(y, "TotalEquity"), first(y, "TotalDebt")
        before = first(y, "NetIncomeBeforeTaxes", "OperatingIncome")
        interest = first(y, "InterestExpense", "InterestInc(Exp)Net-Non-OpTotal", "InterestExpenseNet")
        if own and own > 0:
            figures["Return on equity"] = None if profit[-1] is None else profit[-1] / own * 100
            figures["Debt to equity"] = None if debt is None else debt / own
            if debt is not None and (work := first(y, "OperatingIncome")) is not None:
                figures["Return on capital employed"] = work / (own + debt) * 100
        if before is not None and interest and "NetIncomeBeforeTaxes" in y:
            figures["Interest Coverage Ratio"] = (before + abs(interest)) / abs(interest)

    quarters = dict(statements(body, "interim"))
    if quarters:
        end = max(quarters)
        now, ago = quarters[end], quarters.get(f"{int(end[:4]) - 1}{end[4:]}", {})
        figures["YOY Quarterly sales growth"] = change(
            first(now, "TotalRevenue", "Revenue"), first(ago, "TotalRevenue", "Revenue")
        )
        figures["YOY Quarterly profit growth"] = change(first(now, "NetIncome"), first(ago, "NetIncome"))
    figures["Promoter holding"] = promoters(body)
    data = {c: round(v, 2) for c in COLUMNS if (v := figures.get(c)) is not None}
    return {"name": str(body.get("companyName") or symbol), "data": data}


class Memory:
    """What was downloaded when, so that an interrupted run continues and no request is spent twice."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        try:
            self.all: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            self.all = {"stocks": {}, "requests": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps(self.all, ensure_ascii=False), encoding="utf-8")
        part.replace(self.path)

    def used(self, today: date) -> int:
        return int(self.all["requests"].get(f"{today:%Y-%m}", 0))

    def count(self, today: date) -> None:
        self.all["requests"][f"{today:%Y-%m}"] = self.used(today) + 1
        self.save()  # before the request, so that a crash cannot hide it

    def known(self, symbol: str) -> bool:
        return symbol in self.all["stocks"]

    def older_than(self, symbol: str, today: date, days: int) -> bool:
        s = self.all["stocks"].get(symbol)
        return s is None or (today - date.fromisoformat(s["day"])).days >= days

    def keep(self, symbol: str, today: date, company: dict[str, Any] | None) -> None:
        before = self.all["stocks"].get(symbol, {}).get("company")
        self.all["stocks"][symbol] = {"day": str(today), "company": company or before}
        self.save()

    def companies(self, symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
        known = {s: (self.all["stocks"].get(s) or {}).get("company") for s in symbols}
        return {s: c for s, c in known.items() if c and c["data"]}


def write_screen(path: pathlib.Path, companies: dict[str, dict[str, Any]]) -> int:
    if companies:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Name", "NSE Code", *COLUMNS])
            for symbol, c in sorted(companies.items()):
                w.writerow([c["name"], symbol, *(c["data"].get(x, "") for x in COLUMNS)])
    return len(companies)
