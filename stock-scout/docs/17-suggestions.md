# 17 Live prices, company accounts, news, suggestions

Under **Suggestions** and **Holdings**, the page says "Consider buying", "Wait", "Avoid", "Keep", "Look closer" or "Consider selling", and lists what speaks for and against each stock.

**What a suggestion is:** the balance of fixed rules in a file that you can read and change. **What it is not:** a forecast, or advice from someone who knows you. The rules do not know your income, debts, goals or other savings. Nobody registered with SEBI has checked them. The starting values are common ones, not proven ones.

## 1. Live prices

```bash
kite auth login
scripts/live.sh
```

It asks Kite for the prices of all your stocks every 30 seconds, and stops when the market closes. One request covers 1,000 stocks. While it runs, tables show "Now, today", suggestions and plans use the live price, and you can use fields such as `live_change_pct` as criteria.

The graphs of one day and five days move along, and renew themselves every minute (guide 10). If you start `live.sh` in the middle of the day, it asks for the hours before in its pauses, a few stocks at a time.

A price older than ten minutes is no longer treated as live. The columns then disappear, instead of showing an old price.

**`scout/collector/live.py`**

```python
"""Live prices during market hours, for all stocks in the system.

  scripts/live.sh               every 30 seconds until the market closes
  scripts/live.sh --every 60
  scripts/live.sh --demo        one round of invented prices, no Kite needed

It starts by asking for the hours of today that it missed, so that the graph of today has no hole. It
only reads. Stop it with Ctrl+C at any time.
"""

import argparse
import os
import random
import time
from collections.abc import Callable
from datetime import date, datetime
from datetime import time as clock
from typing import Any

import httpx
import structlog

from scout.collector.kite_cli import KiteCli, KiteError, LoginRequired
from scout.collector.sync import IST, Scout, explain_errors, from_environment, last_minute_day
from scout.common.resilience import CircuitOpenError
from scout.common.service import configure_logging

log = structlog.get_logger()


def market_open(now: datetime) -> bool:
    """Public holidays are not known here. On those days Kite keeps giving the last prices."""
    return now.weekday() < 5 and clock(9, 15) <= now.time() <= clock(15, 31)


class Rounds:
    """Asks for all prices, again and again. On a public holiday Kite repeats the last ones. Prices
    therefore count for the graph of today only after one of them has changed."""

    def __init__(self, kite: KiteCli, scout: Scout, symbols: list[str]) -> None:
        self.kite, self.scout, self.symbols = kite, scout, symbols
        self.first: dict[str, float] = {}
        self.trading = False

    def one(self, now: datetime) -> int:
        quotes = self.kite.quotes(self.symbols)
        self.trading = self.trading or any(
            self.first.get(q["symbol"], q["price"]) != q["price"] for q in quotes
        )
        self.first = self.first or {q["symbol"]: q["price"] for q in quotes}
        if quotes:
            now_ = {"at": now.isoformat(), "trading": self.trading}
            self.scout.call("PUT", "/quotes", [q | now_ for q in quotes])
        return len(quotes)


def fill_gap(kite: KiteCli, scout: Scout, missing: list[dict[str, Any]], today: date, seconds: float) -> None:
    """Brings the five-minute prices of today for as many stocks as fit into the pause between two rounds."""
    until = time.monotonic() + seconds
    while missing and time.monotonic() < until:
        s = missing.pop(0)
        try:
            if bars := kite.minute_candles(s["instrument_token"], today, today):
                scout.put_minutes(s["symbol"], today, today, bars, complete=False)
        except LoginRequired:
            raise
        except (KiteError, CircuitOpenError, httpx.HTTPError) as exc:
            log.warning("gap_not_filled", symbol=s["symbol"], error=str(exc)[:200])


def run(
    kite: KiteCli, scout: Scout, every: float,
    now: Callable[[], datetime] = lambda: datetime.now(IST), sleep: Callable[[float], None] = time.sleep,
) -> int:  # fmt: skip
    begun = now()
    if not market_open(begun):
        log.info("market_closed", hint="live prices exist from 09:15 to 15:30, Monday to Friday")
        return 0
    states = scout.call("GET", "/sync-state")
    if not states:
        log.error("no_stocks", hint="run scripts/sync.sh first")
        return 1
    kite.check_session()
    today = begun.date()
    missing = [s for s in states if last_minute_day(s) != today] if begun.time() >= clock(9, 20) else []
    prices = Rounds(kite, scout, [s["symbol"] for s in states])
    rounds = 0
    while market_open(now()):
        started = time.monotonic()
        try:
            count = prices.one(now())
            rounds += 1
            if rounds == 1 or rounds % 20 == 0:
                log.info("live_prices", stocks=count, rounds=rounds)
        except LoginRequired:
            raise
        except (KiteError, CircuitOpenError, httpx.HTTPError) as exc:  # the next round may work again
            log.warning("round_failed", error=str(exc)[:200])
        if prices.trading:
            fill_gap(kite, scout, missing, today, every * 0.8)
        sleep(max(0, every - (time.monotonic() - started)))
    log.info("market_closed", rounds=rounds)
    return 0


def demo(scout: Scout, at: datetime) -> int:
    from scout_sdk.sample import demo_universe

    known = {s["symbol"] for s in scout.call("GET", "/sync-state")}
    chance = random.Random(at.strftime("%H%M"))  # noqa: S311 - invented prices
    items: list[dict[str, Any]] = []
    for symbol, _, _, candles in demo_universe(at.date()):
        close = candles[-1][4]
        if symbol in known:
            price = round(close * (1 + chance.gauss(0, 0.015)), 2)
            items.append({"symbol": symbol, "price": price, "previous_close": close, "open": close})
    scout.call("PUT", "/quotes", [i | {"at": at.isoformat()} for i in items])
    log.info("demo_prices", stocks=len(items))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--every", type=float, default=30, help="seconds between two rounds, at least 10")
    parser.add_argument("--demo", action="store_true", help="invented prices, once")
    args = parser.parse_args()
    configure_logging("live")
    scout = from_environment()
    if args.demo:
        return demo(scout, datetime.now(IST))
    try:
        return run(KiteCli(os.environ.get("KITE_BIN", "kite")), scout, max(10, args.every))
    except (LoginRequired, CircuitOpenError) as exc:
        log.error("stopped", reason=str(exc))
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    explain_errors(main)
```


**`scripts/live.sh`**

```bash
#!/usr/bin/env bash
# Live prices during market hours. Sign in to Kite first: kite auth login
set -euo pipefail
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.live "$@"
```


Strategies still use daily closing prices. Volume and averages of a half-finished day would mislead them.

## 2. Company accounts from Screener.in

Kite has no company accounts. You download files from [Screener.in](https://www.screener.in) and import them.

**One file for many companies.** Run any stock screen there, [press Export](https://support.screener.in/article/28-export-screen-results), and import the CSV:

```bash
scripts/import.sh accounts ~/Downloads/my-screen.csv
```

Choose the columns with "Edit columns" before you export. These are used if they are there:

| Column on Screener.in | Field here |
|---|---|
| Return on capital employed | `acc_roce_pct` |
| Return on equity | `acc_roe_pct` |
| Profit growth 3Years, Sales growth 3Years | `acc_profit_growth_3y_pct`, `acc_sales_growth_3y_pct` |
| YOY Quarterly profit growth, YOY Quarterly sales growth | `acc_profit_growth_yoy_pct`, `acc_sales_growth_yoy_pct` |
| Debt to equity, Interest Coverage Ratio | `acc_debt_to_equity`, `acc_interest_cover` |
| Price to Earning, Dividend yield, Market Capitalization | `acc_pe`, `acc_dividend_yield_pct`, `acc_market_cap_cr` |
| Promoter holding, Pledged percentage | `acc_promoter_pct`, `acc_pledged_pct` |

Other columns are skipped, and the output names them. If you see a useful one in that list, add it to `COLUMNS` in `accounts.py` and to `extra_fields.py`.

**The Excel file of one company** ("Export to Excel" on its page) works too, but you must say which company it is:

```bash
scripts/import.sh accounts ~/Downloads/Infosys.xlsx --symbol INFY
```

The figures are then calculated from the yearly accounts, so they can differ a little from the website. Compare three companies with Screener.in after your first import.

Import again after each results season. The files are for your own use; check Screener.in's terms before you do anything else with them.

**`scout/collector/accounts.py`**

```python
"""Reads company accounts from files that you downloaded from Screener.in.

Two kinds of file work:
  * the CSV of a screen ("Export" below the results). One file covers many companies. Add columns such as
    "Return on capital employed" with "Edit columns" before you export;
  * the Excel file of one company ("Export to Excel" on its page), with --symbol, because that file
    does not contain the NSE symbol.

Columns that are not known here are listed and skipped, never guessed.
"""

import csv
import pathlib
import re
from typing import Any

import openpyxl

# The name on Screener.in, in small letters -> our name.
COLUMNS = {
    "market capitalization": "acc_market_cap_cr",
    "price to earning": "acc_pe",
    "return on equity": "acc_roe_pct",
    "return on capital employed": "acc_roce_pct",
    "debt to equity": "acc_debt_to_equity",
    "interest coverage ratio": "acc_interest_cover",
    "sales growth 3years": "acc_sales_growth_3y_pct",
    "profit growth 3years": "acc_profit_growth_3y_pct",
    "yoy quarterly sales growth": "acc_sales_growth_yoy_pct",
    "yoy quarterly profit growth": "acc_profit_growth_yoy_pct",
    "dividend yield": "acc_dividend_yield_pct",
    "promoter holding": "acc_promoter_pct",
    "pledged percentage": "acc_pledged_pct",
}
IDENTITY = {"name", "bse code", "nse code", "industry", "industry group", "isin code", "current price"}


class FileProblem(Exception):
    """The file cannot be used. The message says why."""


def number(text: Any) -> float | None:
    if isinstance(text, (int, float)):
        return float(text)
    try:
        return float(str(text).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def simple(header: str) -> str:
    return re.sub(r"\s+", " ", header.replace("_", " ")).strip().lower()


def from_screen(path: pathlib.Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Returns one entry per company, and the columns that were skipped."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        headers = {h: simple(h) for h in reader.fieldnames or [] if h}
        code = next((h for h, s in headers.items() if s == "nse code"), None)
        if code is None:
            raise FileProblem("there is no column “NSE Code”. Is this the CSV of a Screener.in screen?")
        used = {h: COLUMNS[s] for h, s in headers.items() if s in COLUMNS}
        if not used:
            raise FileProblem(
                "none of its columns is known here. Add some with “Edit columns” on Screener.in"
            )
        items = []
        for row in reader:
            data = {name: v for h, name in used.items() if (v := number(row.get(h))) is not None}
            symbol = (row.get(code) or "").strip().upper()
            if symbol and data:
                items.append({"symbol": symbol, "source": path.name[:200], "data": data})
    return items, sorted(h for h, s in headers.items() if s not in COLUMNS and s not in IDENTITY)


def growth(values: list[float | None], years: int) -> float | None:
    """Growth a year, in %. Undefined if the first or the last value is a loss."""
    if len(values) <= years or not values[-1] or not values[-1 - years]:
        return None
    first, last = values[-1 - years], values[-1]
    return (
        None
        if first is None or last is None or first <= 0 or last <= 0
        else ((last / first) ** (1 / years) - 1) * 100
    )


def from_company(path: pathlib.Path, symbol: str) -> dict[str, Any]:
    """Calculates the figures from the sheet "Data Sheet" of a company file."""
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if "Data Sheet" not in book.sheetnames:
        raise FileProblem(
            "there is no sheet “Data Sheet”. Is this the Excel file of a company from Screener.in?"
        )
    sections: dict[str, dict[str, list[float | None]]] = {}
    current = sections.setdefault("META", {})
    for row in book["Data Sheet"].iter_rows(values_only=True):
        name = str(row[0]).strip() if row and row[0] else ""
        if name.rstrip(":").upper() in (
            "PROFIT & LOSS",
            "QUARTERS",
            "BALANCE SHEET",
            "CASH FLOW",
            "PRICE",
            "DERIVED",
        ):
            current = sections.setdefault(name.rstrip(":").upper(), {})
        elif name and name != "Report Date":
            values = [number(v) if v is not None else None for v in row[1:]]
            while values and values[-1] is None:
                values.pop()
            current.setdefault(name.lower(), values)
    book.close()

    def last(section: str, name: str) -> float | None:
        values = sections.get(section, {}).get(name) or [None]
        return values[-1]

    def series(section: str, name: str) -> list[float | None]:
        return sections.get(section, {}).get(name, [])

    profit, sales = series("PROFIT & LOSS", "net profit"), series("PROFIT & LOSS", "sales")
    if not sales and not profit:
        raise FileProblem("no yearly sales or profit found in “Data Sheet”")
    capital, reserves = last("BALANCE SHEET", "equity share capital"), last("BALANCE SHEET", "reserves")
    debt = last("BALANCE SHEET", "borrowings") or 0.0
    before_tax, interest = (
        last("PROFIT & LOSS", "profit before tax"),
        last("PROFIT & LOSS", "interest") or 0.0,
    )
    value = (sections["META"].get("market capitalization") or [None])[0]
    figures: dict[str, float | None] = {
        "acc_market_cap_cr": value,
        "acc_sales_growth_3y_pct": growth(sales, 3),
        "acc_profit_growth_3y_pct": growth(profit, 3),
    }
    if value and profit and profit[-1] and profit[-1] > 0:
        figures["acc_pe"] = value / profit[-1]
    if capital is not None and reserves is not None and (own := capital + reserves) > 0:
        figures["acc_debt_to_equity"] = debt / own
        if profit and profit[-1] is not None:
            figures["acc_roe_pct"] = profit[-1] / own * 100
        if before_tax is not None:
            figures["acc_roce_pct"] = (before_tax + interest) / (own + debt) * 100
    if before_tax is not None and interest > 0:
        figures["acc_interest_cover"] = (before_tax + interest) / interest
    data = {k: round(v, 2) for k, v in figures.items() if v is not None}
    return {"symbol": symbol.upper(), "source": path.name[:200], "data": data}
```


## 3. News

Two ways, and the first always works:

```bash
scripts/import.sh news ~/Downloads/Online_announcements.xml    # a feed that you saved in your browser
scripts/import.sh news                                          # all feeds listed in data/feeds.txt
```

`data/feeds.txt` is empty on purpose. **Add only feeds whose terms allow automatic reading.** The National Stock Exchange offers [feeds with company announcements](https://www.nseindia.in/static/rss-feed), but its [terms of use](https://www.nseindia.in/static/nse-terms-of-use) forbid automated data collection. So open such a feed in your browser, save it, and import the file.

**`data/feeds.txt`**

```text
# Addresses of RSS or Atom feeds, one per line, that scripts/import.sh news reads.
# Add only feeds whose terms allow automatic reading. Lines that do not begin with https:// are ignored.
```


Only headline, link, source and time are stored, for 90 days. A headline is linked to a stock if it carries the company's name. In newspapers only names of two or more words count, because a word such as "Titan" can mean many things. Some headlines will therefore be missed.

Words such as *resigns*, *auditor*, *fraud*, *pledge* or *penalty* raise a flag. A flagged stock is never "Consider buying". A word list does not understand what a headline says, so read it. With a language model, each headline is also read once and gets a kind, such as "results" or "operations stopped", and a second chance to be flagged (guide 18).

**`scout/collector/news.py`**

```python
"""Reads headlines from RSS and Atom files and finds the company they belong to.

Files that you saved in your browser always work. Addresses in data/feeds.txt are fetched as well.
Add only feeds whose terms allow automatic reading: the National Stock Exchange, for example,
publishes feeds for readers, but its terms of use forbid automated collection.
"""

import pathlib
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree

IST = ZoneInfo("Asia/Kolkata")
MAX_BYTES = 5_000_000
ENDINGS = re.compile(r"\b(limited|ltd|private|pvt|the|company|co|corporation|corp|india|industries|inc)\b")


class FeedProblem(Exception):
    """The feed cannot be read. The message says why."""


def simple(name: str, *, loose: bool = False) -> str:
    """“Infosys Ltd.” and “INFOSYS LIMITED” become the same."""
    text = re.sub(r"[^a-z0-9 ]", " ", name.lower().replace("&", " and "))
    text = ENDINGS.sub(" ", text) if loose else re.sub(r"\b(limited|ltd)\b", " ", text)
    return " ".join(text.split())


def names(stocks: list[dict[str, Any]], more: dict[str, str]) -> dict[str, str]:
    """Simplified company name -> symbol. A name that fits two stocks is left out, not guessed."""
    found: dict[str, str | None] = {}
    for s in stocks:
        for name in {s.get("name") or "", more.get(s["symbol"], "")} - {""}:
            for key in {simple(name), simple(name, loose=True)}:
                if len(key) >= 3:
                    found[key] = s["symbol"] if found.get(key, s["symbol"]) == s["symbol"] else None
    return {k: v for k, v in found.items() if v}


def when(text: str) -> datetime | None:
    text = text.strip()
    try:
        return datetime.strptime(text, "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)  # as NSE writes it
    except ValueError:
        pass
    for read in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            t = read(text)
        except (ValueError, TypeError):
            continue
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    return None


def items(xml: bytes, source: str) -> list[dict[str, Any]]:
    if len(xml) > MAX_BYTES:
        raise FeedProblem("the file is larger than 5 MB")
    try:
        root = ElementTree.fromstring(xml)
    except Exception as exc:  # noqa: BLE001 - broken XML and forbidden constructs alike
        raise FeedProblem(f"not a readable feed ({type(exc).__name__})") from None
    out = []
    for node in root.iter():
        if node.tag.rpartition("}")[2] not in ("item", "entry"):
            continue
        part = {c.tag.rpartition("}")[2]: c for c in node}

        def text(*tags: str, part: dict[str, Any] = part) -> str:
            found = next((part[t] for t in tags if t in part), None)
            raw = "" if found is None else (found.text or found.get("href") or "")
            return " ".join(re.sub(r"<[^>]+>", " ", raw).split())

        published = when(text("pubDate", "published", "updated", "date"))
        if published and (link := text("link", "guid", "id")).startswith(("http://", "https://")):
            out.append({"title": text("title"), "text": text("description", "summary"), "url": link,
                        "source": source, "published": published})  # fmt: skip
    return out


def assign(entries: list[dict[str, Any]], known: dict[str, str]) -> list[dict[str, Any]]:
    """Exchange feeds have the company as title. In newspapers the name stands somewhere in the title,
    so there only names of two or more words count: single words such as “Titan” mean too many things."""
    out = []
    for e in entries:
        exact = known.get(simple(e["title"])) or known.get(simple(e["title"], loose=True))
        if exact:
            symbols, title = {exact}, e["text"].split("|SUBJECT")[0].strip() or e["title"]
        else:
            words = f" {simple(e['title'])} "
            symbols = {s for name, s in known.items() if " " in name and f" {name} " in words}
            title = e["title"]
        for symbol in sorted(symbols):
            if len(title) >= 3 and re.fullmatch(r"https?://[^\s\"'<>]{4,900}", e["url"]):
                out.append({"symbol": symbol, "title": title[:300], "url": e["url"], "source": e["source"][:100],
                            "published": e["published"].isoformat()})  # fmt: skip
    return out


def feeds(path: pathlib.Path) -> list[str]:
    if not path.exists():
        return []
    lines = [x.strip() for x in path.read_text(encoding="utf-8").splitlines()]
    return [x for x in lines if x.startswith("https://")]


def fetch(url: str) -> bytes:
    try:
        r = httpx.get(
            url, timeout=20, follow_redirects=True, headers={"user-agent": "stock-scout (personal use)"}
        )
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise FeedProblem(f"not reachable ({type(exc).__name__})") from None
    return r.content
```


**`scout/collector/imports.py`**

```python
"""Imports company accounts and news.

scripts/import.sh accounts screen.csv                      a screen exported from Screener.in
scripts/import.sh accounts Infosys.xlsx --symbol INFY      the Excel file of one company
scripts/import.sh news announcements.xml                   a feed that you saved in your browser
scripts/import.sh news                                     the feeds listed in data/feeds.txt
"""

import argparse
import csv
import pathlib
import sys
from urllib.parse import urlsplit

import structlog

from scout.collector import accounts, news
from scout.collector.sync import Scout, explain_errors, from_environment
from scout.common.service import configure_logging

log = structlog.get_logger()


def import_accounts(scout: Scout, files: list[pathlib.Path], symbol: str | None) -> int:
    known = {s["symbol"] for s in scout.call("GET", "/sync-state")}
    failed = 0
    skipped: list[str]
    for path in files:
        try:
            if path.suffix.lower() == ".xlsx":
                if not symbol:
                    raise accounts.FileProblem("say which company it is, for example: --symbol INFY")
                items, skipped = [accounts.from_company(path, symbol)], []
            else:
                items, skipped = accounts.from_screen(path)
        except (accounts.FileProblem, OSError, UnicodeDecodeError) as exc:
            log.error("not_imported", file=path.name, reason=str(exc))
            failed = 1
            continue
        mine = [i for i in items if i["symbol"] in known]
        if mine:
            scout.call("PUT", "/accounts", mine)
        log.info("accounts_imported", file=path.name, companies=len(mine), not_in_your_list=len(items) - len(mine),
                 figures=sorted({k for i in mine for k in i["data"]}), skipped_columns=skipped)  # fmt: skip
    return failed


def import_news(scout: Scout, files: list[pathlib.Path], feeds: pathlib.Path, universe: pathlib.Path) -> int:
    with universe.open(newline="", encoding="utf-8-sig") as f:
        official = {r["Symbol"].strip(): r.get("Company Name", "") for r in csv.DictReader(f)}
    known = news.names(scout.call("GET", "/sync-state"), official)
    sources: list[pathlib.Path | str] = list(files) if files else list(news.feeds(feeds))
    if not sources:
        log.error("no_source", hint=f"name a file, or add addresses to {feeds}")
        return 1
    failed = 0
    for s in sources:
        name = s.name if isinstance(s, pathlib.Path) else (urlsplit(s).hostname or "feed")
        try:
            entries = news.items(s.read_bytes() if isinstance(s, pathlib.Path) else news.fetch(s), name)
        except (news.FeedProblem, OSError) as exc:
            log.error("not_imported", source=name, reason=str(exc))
            failed = 1
            continue
        found = news.assign(entries, known)
        new = scout.call("PUT", "/news", found[:3000])["new"] if found else 0
        log.info("news_imported", source=name, headlines=len(entries), about_your_stocks=len(found), new=new)
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("what", choices=["accounts", "news"])
    parser.add_argument("files", nargs="*", type=pathlib.Path)
    parser.add_argument("--symbol", help="NSE symbol, for the Excel file of one company")
    args = parser.parse_args()
    configure_logging("import")
    if args.what == "accounts" and not args.files:
        sys.exit("Name at least one file from Screener.in.")
    scout = from_environment()
    if args.what == "accounts":
        return import_accounts(scout, args.files, args.symbol)
    return import_news(scout, args.files, pathlib.Path("data/feeds.txt"), pathlib.Path("data/universe.csv"))


if __name__ == "__main__":
    explain_errors(main)
```


**`scripts/import.sh`**

```bash
#!/usr/bin/env bash
# Imports company accounts or news. Run it without options to see examples.
set -euo pipefail
# Paths of files are meant from where you are, so make them absolute before changing the folder.
args=()
for a in "$@"; do [[ -f "$a" ]] && args+=("$(realpath "$a")") || args+=("$a"); done
set -- "${args[@]:---help}"
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.imports "$@"
```


## 4. The rules

**`plugins/advice.yaml`**

```text
# The rules behind "Consider buying", "Wait", "Avoid" and "Consider selling".
#
# Each check speaks for a stock, against it, or not at all. The score is the weighted balance, from
# -100 (everything against) to 100 (everything for). Checks without data do not count.
# Change numbers, remove checks or add some: the next suggestion uses the new file.
# These are common starting values, not proven ones. "Check these rules on the past" on the page
# tests the price checks. Company accounts cannot be tested, because they have no history here.
consider_buying_from: 40
avoid_below: -20

checks:
  # ---------- price ----------
  - name: Trend
    weight: 2
    for: [{ field: close, op: ">", other: sma200 }, { field: sma200_slope_20d, op: ">", value: 0 }]
    against: [{ field: close, op: "<", other: sma200 }]
    good: The price is above a rising 200-day average
    bad: The price is below its 200-day average
  - name: Strength over a year
    weight: 2
    for: [{ field: mom_12_1, op: ">", value: 10 }]
    against: [{ field: mom_12_1, op: "<", value: -10 }]
    good: It rose by more than 10% over the past year, without the latest month
    bad: It fell by more than 10% over the past year, without the latest month
  - name: Distance from the 50-day average
    weight: 1
    for: [{ field: pct_from_sma50, op: between, low: -5, high: 10 }]
    against: [{ field: pct_from_sma50, op: ">", value: 20 }]
    good: The price is close to its 50-day average
    bad: The price is more than 20% above its 50-day average, so a setback is likely to hurt
  - name: Swings
    weight: 1
    for: [{ field: volatility_63d, op: "<", value: 30 }]
    against: [{ field: volatility_63d, op: ">", value: 50 }]
    good: It swings less than most stocks
    bad: It swings very widely
  - name: Traded value
    weight: 1
    for: [{ field: turnover_cr_20d, op: ">=", value: 20 }]
    against: [{ field: turnover_cr_20d, op: "<", value: 5 }]
    good: More than ₹20 crore is traded on an average day
    bad: Little is traded, so selling quickly may cost you
  # ---------- today ----------
  - name: Today's move
    weight: 2
    against: [{ field: live_change_pct, op: "<", value: -5 }]
    bad: It is down by more than 5% today. Find out why first
  # ---------- company accounts ----------
  - name: Return on capital
    weight: 2
    for: [{ field: acc_roce_pct, op: ">", value: 15 }]
    against: [{ field: acc_roce_pct, op: "<", value: 8 }]
    good: It earns more than 15% on the capital it uses
    bad: It earns less than 8% on the capital it uses
  - name: Profit growth
    weight: 2
    for: [{ field: acc_profit_growth_3y_pct, op: ">", value: 10 }]
    against: [{ field: acc_profit_growth_3y_pct, op: "<", value: 0 }]
    good: Profit grew by more than 10% a year over three years
    bad: Profit is lower than three years ago
  - name: Debt
    weight: 1
    for: [{ field: acc_debt_to_equity, op: "<", value: 0.5 }]
    against: [{ field: acc_debt_to_equity, op: ">", value: 1.5 }]
    good: It has little debt
    bad: It has a lot of debt (normal for banks and lenders, not for others)
  - name: Price against profit
    weight: 1
    for: [{ field: acc_pe, op: between, low: 0, high: 25 }]
    against: [{ field: acc_pe, op: ">", value: 60 }]
    good: You pay less than 25 years of today's profit
    bad: You pay more than 60 years of today's profit
  - name: Pledged shares
    weight: 1
    against: [{ field: acc_pledged_pct, op: ">", value: 20 }]
    bad: The founders have pledged more than 20% of their shares for loans
```


- Each check speaks for a stock, against it, or neither. Its weight says how much it counts.
- The score is the balance from −100 to 100. Checks without data do not count, and the page names them.
- From 40 points: "Consider buying". Below −20: "Avoid", or "Consider selling" if you hold the stock.
- A serious headline, or more than 25% of your holdings in one stock, is always mentioned.

The file is read again for every suggestion, so a change counts at once. A mistake in it is explained on the page.

**`scout/screener/advice.py`**

```python
"""Suggestions: fixed rules that speak for or against a stock, and say why.

The rules are data, in plugins/advice.yaml. No language model decides here, so the same figures always
give the same suggestion, and every reason can be checked. A model may have marked a headline as serious.
That works like a word on the list below: it can hold back “Consider buying”, never cause it. The
rules know nothing about the person who asks: not the income, the debts, the goals or the nerves.
"""

import pathlib
import re
from typing import Any, Literal

import numpy as np
import pandas as pd
import yaml
from pydantic import Field, ValidationError

from scout.common import rules
from scout.common.contracts import Rule, Strict
from scout.common.extra_fields import ACCOUNT_FIELDS, TODAY_FIELDS
from scout_sdk import Params, Strategy

LARGE_SHARE_PCT = 25  # of all holdings in one stock
# Headlines that a person should read before doing anything. The words only raise a flag. They always
# count, also if a language model has read the headline and found nothing.
SERIOUS = re.compile(
    r"\b(resign\w*|auditor\w*|default\w*|fraud\w*|forensic|insolven\w*|bankrupt\w*|raid\w*|search and seizure|"
    r"penalt\w*|show cause|investigat\w*|suspen\w*|delist\w*|downgrad\w*|pledge\w*|encumbrance|"
    r"litigation|arrest\w*)\b",
    re.I,
)


class Check(Strict):
    name: str = Field(max_length=80)
    weight: float = Field(default=1, gt=0, le=10)
    speaks_for: list[Rule] = Field(default=[], alias="for")
    speaks_against: list[Rule] = Field(default=[], alias="against")
    good: str = ""
    bad: str = ""

    @property
    def fields(self) -> list[str]:
        return rules.names_in([*self.speaks_for, *self.speaks_against])


class Policy(Strict):
    consider_buying_from: float = Field(ge=-100, le=100)
    avoid_below: float = Field(ge=-100, le=100)
    checks: list[Check] = Field(min_length=1, max_length=40)


Check.model_rebuild()


def load(path: pathlib.Path, known: set[str]) -> Policy:
    try:
        policy = Policy(**yaml.safe_load(path.read_text(encoding="utf-8")))
        for c in policy.checks:
            if not c.fields:
                raise rules.RuleError(f"the check “{c.name}” has no criteria")
            rules.check([*c.speaks_for, *c.speaks_against], known)
    except FileNotFoundError:
        raise rules.RuleError(f"{path} is missing, so there are no suggestions") from None
    except (yaml.YAMLError, TypeError) as exc:
        raise rules.RuleError(f"{path.name} cannot be read: {exc}") from None
    except ValidationError as exc:
        first = exc.errors()[0]
        raise rules.RuleError(f"{path.name}, {'.'.join(map(str, first['loc']))}: {first['msg']}") from None
    if policy.avoid_below >= policy.consider_buying_from:
        raise rules.RuleError(f"{path.name}: avoid_below must be lower than consider_buying_from")
    return policy


def votes(checks: list[Check], f: pd.DataFrame) -> pd.DataFrame:
    """One column per check: 1 for, -1 against, 0 neither, empty if a figure is missing."""
    result = {}
    for i, c in enumerate(checks):
        good = rules.match_all(c.speaks_for, f) if c.speaks_for else pd.Series(False, index=f.index)
        bad = rules.match_all(c.speaks_against, f) if c.speaks_against else pd.Series(False, index=f.index)
        vote = pd.Series(np.where(bad, -1.0, np.where(good, 1.0, 0.0)), index=f.index)
        result[i] = vote.where(f[c.fields].notna().all(axis=1))
    return pd.DataFrame(result, index=f.index)


def score(checks: list[Check], v: pd.DataFrame) -> pd.Series:
    """The weighted balance from -100 to 100, or empty if nothing is known."""
    weight = np.array([c.weight for c in checks])
    # A check that can only speak against, and does not, is left out: silence is neither praise nor blame.
    counts = v.notna() & ((v != 0) | np.array([bool(c.speaks_for) for c in checks]))
    most = counts.to_numpy() @ weight
    balance = v.fillna(0).to_numpy() @ weight
    return pd.Series(np.where(most > 0, balance / np.where(most > 0, most, 1) * 100, np.nan), index=v.index)


Label = Literal["Consider buying", "Wait", "Avoid", "Keep", "Look closer", "Consider selling"]


def label(points: float, p: Policy, *, held: bool, flagged: bool) -> Label:
    if held:
        if points < p.avoid_below:
            return "Consider selling"
        return "Look closer" if flagged or points < 0 else "Keep"
    if points < p.avoid_below:
        return "Avoid"
    return "Consider buying" if points >= p.consider_buying_from and not flagged else "Wait"


def stop_distance(atr_pct: float) -> float | None:
    """A distance for a stop-loss: three average daily ranges, so that normal swings do not trigger it."""
    return None if pd.isna(atr_pct) else round(min(max(3 * float(atr_pct), 5.0), 20.0), 1)


def suggest(
    p: Policy, f: pd.DataFrame, holdings: list[dict[str, Any]], news: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    v = votes(p.checks, f)
    points = score(p.checks, v)
    held = {h["symbol"]: h for h in holdings}
    all_value = sum(h["quantity"] * h["last_price"] for h in holdings)
    out = []
    for symbol in f.index:
        row, vote = f.loc[symbol], v.loc[symbol]
        if pd.isna(points[symbol]):
            continue
        good = [c.good for i, c in enumerate(p.checks) if vote[i] == 1 and c.good]
        bad = [c.bad for i, c in enumerate(p.checks) if vote[i] == -1 and c.bad]
        mine = [n for n in news if n["symbol"] == symbol]
        for n in mine:
            n["flag"] = bool(SERIOUS.search(n["title"]) or n.get("serious"))
        mine.sort(
            key=lambda n: (not n["flag"], n.get("kind") == "routine notice")
        )  # what matters comes first
        serious = [n["title"] for n in mine if n["flag"]]
        private = []  # what only the owner may read, so it is never sent to a language model
        if serious:
            bad.append(f"Read this headline first: {serious[0]}")
        h, share = held.get(symbol), None
        if h and all_value > 0:
            share = h["quantity"] * h["last_price"] / all_value * 100
            if share > LARGE_SHARE_PCT:
                private.append(f"It makes up {share:.0f}% of your holdings already")
                bad += private
        used = dict.fromkeys(name for c in p.checks for name in c.fields)
        price = row["live_price"] if pd.notna(row.get("live_price")) else row["close"]
        out.append({
            "symbol": symbol, "name": str(row["name"]), "price": round(float(price), 2),
            "live": bool(pd.notna(row.get("live_price"))),
            "suggestion": label(float(points[symbol]), p, held=h is not None, flagged=bool(serious)),
            "score": round(float(points[symbol])), "for": good, "against": bad,
            "private": private, "figures": {k: round(float(row[k]), 2) for k in used if pd.notna(row[k])},
            "not_known": [c.name for i, c in enumerate(p.checks) if pd.isna(vote[i])],
            "accounts": bool(row[[a for a in ACCOUNT_FIELDS if a in f.columns]].notna().any()),
            "stop_pct": stop_distance(row["atr_pct"]), "news": mine,
            "held": None if h is None else {
                "quantity": h["quantity"], "average_price": h["average_price"], "share_pct": round(share or 0, 1),
                "gain_pct": round((float(price) / h["average_price"] - 1) * 100, 1) if h["average_price"] else None,
            },
        })  # fmt: skip
    return sorted(out, key=lambda x: (-x["score"], x["symbol"]))


def as_strategy(p: Policy) -> Strategy:
    """The price checks as a strategy, so that the backtest can say whether they ever helped."""
    checks = [c for c in p.checks if not TODAY_FIELDS.keys() & set(c.fields)]
    if not checks:
        raise rules.RuleError("there is no check on prices alone, so nothing can be tested on the past")

    def screen(f: pd.DataFrame, _: Params) -> pd.Series:
        return score(checks, votes(checks, f)) >= p.consider_buying_from

    return Strategy(
        id="advice", name="Price rules behind “Consider buying”", idea="", risk="", params=Params,
        rank_by="mom_12_1", descending=True, evidence=("close",), screen=screen, keywords=(), version="",
    )  # fmt: skip


def remarks(rows: list[dict[str, Any]]) -> list[str]:
    notes = [
        "These suggestions follow fixed rules. They do not know your income, debts, goals or other savings, "
        "and nobody registered with SEBI has checked them. The decision is yours."
    ]
    if rows and not any(r["accounts"] for r in rows):
        notes.append("No company accounts are imported, so only prices were judged.")
    return notes
```


**`scout/screener/today.py`**

```python
"""Joins live prices and company accounts to the stored figures of each stock."""

from typing import Any

import numpy as np
import pandas as pd

from scout.common.extra_fields import TODAY_FIELDS


def join(f: pd.DataFrame, body: dict[str, Any]) -> pd.DataFrame:
    """A copy of the frame with a column for every field of today. What is not known stays empty."""
    quotes = pd.DataFrame(body["quotes"], columns=["symbol", "price", "previous_close", "open"])
    quotes = quotes.set_index("symbol").astype(float).reindex(f.index)
    figures = pd.DataFrame({a["symbol"]: a["data"] for a in body["accounts"]}).T.reindex(f.index)
    price = quotes["price"]
    live = {
        "live_price": price,
        "live_change_pct": (price / quotes["previous_close"] - 1) * 100,
        "live_from_open_pct": (price / quotes["open"] - 1) * 100,
        "live_pct_from_sma200": (price / f["sma200"] - 1) * 100,
        "live_pct_from_52w_high": (price / f["high_52w"] - 1) * 100,
    }
    extra = pd.DataFrame(index=f.index)
    for name in TODAY_FIELDS:
        extra[name] = live[name] if name in live else figures.get(name, np.nan)
    return pd.concat([f, extra.astype(float)], axis=1)
```


**`scout/marketdata/today.py`**

```python
"""SQL for what has no history: the latest price, company accounts, headlines."""

import json
from typing import Any

from scout.common.contracts import Accounts, HeadlineLabel, NewsItem, Quote
from scout.common.db import Pool

KEEP_NEWS_DAYS = 90


async def put_quotes(pool: Pool, items: list[Quote]) -> int:
    """Stores each price unless a newer one is there. Prices of unknown stocks are ignored."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into quotes (symbol, price, previous_close, open, at)
               select %s, %s, %s, %s, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol) do update set price = excluded.price, open = excluded.open,
                 previous_close = excluded.previous_close, at = excluded.at
               where quotes.at <= excluded.at""",
            [(q.symbol, q.price, q.previous_close, q.open, q.at, q.symbol) for q in items],
        )
        return max(cur.rowcount, 0)


async def quotes(pool: Pool) -> list[dict[str, Any]]:
    """Only prices of the last ten minutes. An older one is not a live price any more."""
    async with pool.connection() as conn:
        cur = await conn.execute("select * from quotes where at > now() - interval '10 minutes'")
        return await cur.fetchall()


async def put_accounts(pool: Pool, items: list[Accounts]) -> int:
    """Figures from a second file are added to those from the first; the same figure is replaced."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into accounts (symbol, data, source)
               select %s, %s::jsonb, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol) do update set data = accounts.data || excluded.data,
                 source = excluded.source, imported_at = now()""",
            [(a.symbol, json.dumps(a.data), a.source, a.symbol) for a in items],
        )
        return max(cur.rowcount, 0)


async def accounts(pool: Pool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select symbol, data, source, imported_at::date as imported from accounts")
        return await cur.fetchall()


async def put_news(pool: Pool, items: list[NewsItem]) -> int:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into news (symbol, title, url, source, published)
               select %s, %s, %s, %s, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol, url, title) do nothing""",
            [(n.symbol, n.title, n.url, n.source, n.published, n.symbol) for n in items],
        )
        added = max(cur.rowcount, 0)
        await cur.execute(
            "delete from news where published < now() - make_interval(days => %s)", (KEEP_NEWS_DAYS,)
        )
        return added


async def unread_news(pool: Pool, limit: int) -> list[dict[str, Any]]:
    """Headlines that the language model has not seen, the newest first. Old ones are not worth a call."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select id, title from news where kind is null and published > now() - interval '30 days'
               order by published desc limit %s""",
            (limit,),
        )
        return await cur.fetchall()


async def label_news(pool: Pool, items: list[HeadlineLabel]) -> int:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            "update news set kind = %s, serious = %s where id = %s",
            [(n.kind, n.serious, n.id) for n in items],
        )
        return max(cur.rowcount, 0)


async def news(pool: Pool, symbols: list[str], days: int) -> list[dict[str, Any]]:
    """The newest headlines, at most ten for each stock."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select symbol, title, url, source, published, kind, serious from (
                 select *, row_number() over (partition by symbol order by published desc) as n
                 from news where symbol = any(%s) and published > now() - make_interval(days => %s)) x
               where n <= 10 order by symbol, published desc""",
            (symbols, days),
        )
        return await cur.fetchall()
```


## 5. Do the rules work?

Press **Check these rules on the past**. It tests the price checks month by month, like any strategy (guide 07). Company accounts, live prices and news cannot be tested, because only today's values are known.

To test them on single stocks, tick some under **Suggestions**, or press **Test my holdings on the past** (guide 07, part 5).

If the result says "unproven", believe it. A list of good reasons is still only a list of good reasons.

## 6. Who sees suggestions

Only the role admin, which means you. Giving recommendations on securities to other people may need a registration with SEBI, even without payment (guide 15). The agents add the label to their answers for the admin only. The language model does not make suggestions. It can explain one when you press **Explain in plain words** (guide 18).

## Checkpoint

**`tests/unit/test_advice.py`**

```python
import pathlib

import numpy as np
import pandas as pd
import pytest

from scout.common.extra_fields import TODAY_FIELDS
from scout.common.rules import RuleError
from scout.screener import advice, today
from scout_sdk import FIELDS

KNOWN = {*FIELDS, *TODAY_FIELDS}
POLICY = advice.load(pathlib.Path("plugins/advice.yaml"), KNOWN)
GOOD = {"close": 110, "sma200": 100, "sma200_slope_20d": 1, "mom_12_1": 30, "pct_from_sma50": 3, "volatility_63d": 20,
        "turnover_cr_20d": 100, "atr_pct": 2, "acc_roce_pct": 25, "acc_profit_growth_3y_pct": 20, "acc_debt_to_equity": 0.1,
        "acc_pe": 18, "acc_pledged_pct": 0, "live_change_pct": 1, "live_price": 111}  # fmt: skip
BAD = {"close": 90, "sma200": 100, "sma200_slope_20d": -1, "mom_12_1": -30, "pct_from_sma50": 30, "volatility_63d": 60,
       "turnover_cr_20d": 1, "atr_pct": 9, "acc_roce_pct": 2, "acc_profit_growth_3y_pct": -5, "acc_debt_to_equity": 3,
       "acc_pe": 90, "acc_pledged_pct": 50, "live_change_pct": -8, "live_price": 85}  # fmt: skip


def frame(**stocks):
    f = pd.DataFrame(stocks).T.reindex(columns=sorted(KNOWN)).astype(float)
    f.insert(0, "name", f.index)
    return f


def one(values, holdings=(), news=()):
    return advice.suggest(POLICY, frame(X=values), list(holdings), list(news))[0]


def held(share=10.0):
    return [
        {"symbol": "X", "quantity": share, "average_price": 1.0, "last_price": 1.0},
        {"symbol": "OTHER", "quantity": 100 - share, "average_price": 1.0, "last_price": 1.0},
    ]


def test_clear_cases():
    a, b = one(GOOD), one(BAD)
    assert (a["suggestion"], a["score"], a["against"]) == ("Consider buying", 100, [])
    assert (b["suggestion"], b["score"], b["for"]) == ("Avoid", -100, [])
    assert one(GOOD, held())["suggestion"] == "Keep" and one(BAD, held())["suggestion"] == "Consider selling"


def test_every_reason_belongs_to_a_figure():
    a = one(GOOD | {"acc_roce_pct": 3})
    assert "It earns less than 8% on the capital it uses" in a["against"] and a["score"] < 100


def test_missing_figures_are_named_and_not_guessed():
    without = {k: v for k, v in GOOD.items() if not k.startswith(("acc_", "live_"))}
    a = one(without)
    assert a["score"] == 100 and "Debt" in a["not_known"] and not a["accounts"]
    assert "only prices" in " ".join(advice.remarks([a]))
    assert advice.suggest(POLICY, frame(X={"close": 1}), [], []) == []  # nothing known: no suggestion


def test_silence_of_a_warning_check_is_not_praise():
    assert one(GOOD)["score"] == one({k: v for k, v in GOOD.items() if k != "acc_pledged_pct"})["score"]


@pytest.mark.parametrize(
    "title", ["Auditor resigns", "Penalty by SEBI", "Promoter pledges shares", "Fraud reported"]
)
def test_a_serious_headline_stops_a_buy_suggestion(title):
    news = [{"symbol": "X", "title": title, "url": "https://x.y/z", "source": "t", "published": None}]
    a = one(GOOD, news=news)
    assert a["suggestion"] == "Wait" and title in a["against"][-1]
    assert one(GOOD, held(), news)["suggestion"] == "Look closer"


def test_an_ordinary_headline_changes_nothing():
    news = [
        {
            "symbol": "X",
            "title": "Board meeting on results",
            "url": "https://x.y/z",
            "source": "t",
            "published": None,
        }
    ]
    assert one(GOOD, news=news)["suggestion"] == "Consider buying"


def test_too_much_in_one_stock_is_mentioned():
    assert any("60% of your holdings" in x for x in one(GOOD, held(60))["against"])
    assert one(GOOD, held(60))["held"]["share_pct"] == 60


@pytest.mark.parametrize(("atr", "stop"), [(0.5, 5), (3, 9), (30, 20), (np.nan, None)])
def test_stop_distance_follows_the_daily_range(atr, stop):
    assert advice.stop_distance(atr) == stop


def test_only_price_checks_go_into_the_backtest():
    s = advice.as_strategy(POLICY)
    f = frame(A=GOOD, B=BAD).drop(columns=list(TODAY_FIELDS))
    assert list(s.screen(f, s.params())) == [True, False]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("consider_buying_from: 40", "avoid_below"),
        ("{consider_buying_from: 1, avoid_below: 5, checks: [{name: x, for: [{field: close, op: '>', value: 1}]}]}", "lower"),
        ("{consider_buying_from: 9, avoid_below: 5, checks: [{name: x, for: [{field: nope, op: '>', value: 1}]}]}", "nope"),
        ("{consider_buying_from: 9, avoid_below: 5, checks: [{name: x}]}", "no criteria"),
        ("[", "cannot be read"),
    ],
)  # fmt: skip
def test_a_broken_file_is_explained(tmp_path, text, reason):
    (tmp_path / "advice.yaml").write_text(text)
    with pytest.raises(RuleError, match=reason):
        advice.load(tmp_path / "advice.yaml", KNOWN)


def test_live_figures_are_calculated_from_the_quote():
    f = frame(A={"close": 100, "sma200": 80, "high_52w": 120}, B={"close": 1}).drop(
        columns=list(TODAY_FIELDS)
    )
    quotes = [{"symbol": "A", "price": 126.0, "previous_close": 120.0, "open": None, "at": "x"}]
    out = today.join(f, {"quotes": quotes, "accounts": [{"symbol": "B", "data": {"acc_pe": 7}}]})
    assert out.at["A", "live_change_pct"] == pytest.approx(5) and out.at[
        "A", "live_pct_from_52w_high"
    ] == pytest.approx(5)
    assert (
        np.isnan(out.at["A", "live_from_open_pct"])
        and np.isnan(out.at["B", "live_price"])
        and out.at["B", "acc_pe"] == 7
    )
```


**`tests/unit/test_live.py`**

```python
from datetime import datetime, timedelta

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.collector.live import market_open, run
from scout.collector.sync import IST

OPEN = datetime(2026, 12, 24, 15, 30, tzinfo=IST)


class Kite:
    def __init__(self, *answers):
        self.answers, self.gaps = list(answers), []

    def minute_candles(self, token, start, end):
        self.gaps.append(token)
        return [("2026-12-24T09:15:00+05:30", 1, 1, 1, 1, 1)]

    def check_session(self):
        pass

    def quotes(self, symbols):
        answer = self.answers.pop(0) if self.answers else []
        if isinstance(answer, Exception):
            raise answer
        return answer


class Scout:
    def __init__(self):
        self.sent, self.minutes = [], []

    def call(self, method, path, body=None):
        if path == "/sync-state":
            return [{"symbol": "A", "instrument_token": 7, "last_minute": None}]
        self.sent.append(body)

    def put_minutes(self, symbol, first, last, bars, *, complete):
        self.minutes.append((symbol, first, last, complete))


def clock(start=OPEN, step=30):
    times = (start + timedelta(seconds=step * i) for i in range(1000))
    return lambda: next(times)


QUOTE = {"symbol": "A", "price": 1.0, "previous_close": 1.0, "open": 1.0}


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("2026-12-24 09:14", False),
        ("2026-12-24 09:15", True),
        ("2026-12-24 15:31", True),
        ("2026-12-24 15:32", False),
        ("2026-12-26 11:00", False),
    ],
)
def test_market_hours(when, expected):
    assert market_open(datetime.fromisoformat(when).replace(tzinfo=IST)) is expected


def test_it_sends_prices_and_ends_with_the_market():
    scout = Scout()
    assert run(Kite([QUOTE], [QUOTE]), scout, 30, clock(), lambda _: None) == 0
    assert scout.sent and scout.sent[0][0]["at"].startswith("2026-12-24T15:3")


def test_one_failed_round_does_not_end_it():
    scout = Scout()
    run(Kite(KiteError("busy"), [QUOTE]), scout, 30, clock(OPEN.replace(minute=28)), lambda _: None)
    assert len(scout.sent) == 1


def test_a_lost_session_ends_it():
    with pytest.raises(LoginRequired):
        run(Kite(LoginRequired("sign in")), Scout(), 30, clock(), lambda _: None)


def test_nothing_is_asked_when_the_market_is_closed():
    assert run(Kite(AssertionError()), Scout(), 30, clock(OPEN.replace(hour=20)), lambda _: None) == 0


def test_prices_count_for_the_graph_only_when_the_market_moves():
    scout, higher = Scout(), QUOTE | {"price": 1.1}
    run(Kite([QUOTE], [QUOTE], [higher], [higher]), scout, 30, clock(OPEN.replace(minute=26)), lambda _: None)
    assert [s[0]["trading"] for s in scout.sent] == [False, False, True, True]
    holiday = Scout()  # Kite repeats the last price all day
    kite = Kite(*[[QUOTE]] * 5)
    run(kite, holiday, 30, clock(OPEN.replace(minute=26)), lambda _: None)
    assert not any(s[0]["trading"] for s in holiday.sent) and holiday.minutes == [] == kite.gaps


def test_the_hours_before_the_start_are_filled_once():
    scout, higher = Scout(), QUOTE | {"price": 1.1}
    kite = Kite([QUOTE], [higher], [QUOTE], [higher])
    run(kite, scout, 30, clock(OPEN.replace(hour=11)), lambda _: None)
    day = OPEN.date()
    assert kite.gaps == [7] and scout.minutes == [("A", day, day, False)]
```


**`tests/unit/test_accounts.py`**

```python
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
```


**`tests/unit/test_news.py`**

```python
import pytest

from scout.collector.news import FeedProblem, assign, feeds, items, names, simple, when

STOCKS = [{"symbol": "INFY", "name": "INFOSYS"}, {"symbol": "TITAN", "name": "TITAN COMPANY"}, {"symbol": "SBIN", "name": "STATE BANK OF INDIA"},
          {"symbol": "X1", "name": "ACME INDIA"}, {"symbol": "X2", "name": "ACME"}]  # fmt: skip
KNOWN = names(STOCKS, {"INFY": "Infosys Ltd."})
NSE = """<?xml version="1.0"?><rss><channel><item><title>Infosys Limited</title><link>https://nse.example/1.xml</link>
<description>Infosys Limited has informed the Exchange about Resignation of Auditor |SUBJECT: Change</description>
<pubDate>24-Dec-2026 15:51:15</pubDate></item></channel></rss>"""
PAPER = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>State Bank of India raises rates; Titan falls &amp; rises</title>
<link href="https://paper.example/a?b=1"/><updated>2026-12-24T10:00:00Z</updated><summary>&lt;b&gt;x&lt;/b&gt;</summary></entry></feed>"""


def test_an_exchange_feed():
    (n,) = assign(items(NSE.encode(), "nse.xml"), KNOWN)
    assert (
        n["symbol"] == "INFY"
        and n["title"] == "Infosys Limited has informed the Exchange about Resignation of Auditor"
    )
    assert n["published"] == "2026-12-24T15:51:15+05:30"


def test_a_newspaper_feed_uses_only_unmistakable_names():
    found = assign(items(PAPER.encode(), "paper"), KNOWN)
    assert [n["symbol"] for n in found] == ["SBIN"]  # "Titan" alone could be anything


def test_a_name_that_fits_two_stocks_is_not_used():
    assert simple("Acme Ltd") == "acme" and "acme" not in KNOWN


@pytest.mark.parametrize(
    "xml",
    [
        "not xml",
        '<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss>&b;</rss>',
        '<!DOCTYPE x [<!ENTITY f SYSTEM "file:///etc/passwd">]><rss>&f;</rss>',
        "<rss>" + " " * 5_000_001 + "</rss>",
    ],
)
def test_broken_and_hostile_files_are_refused(xml):
    with pytest.raises(FeedProblem):
        items(xml.encode(), "x")


def test_links_with_other_schemes_are_dropped():
    assert items(NSE.replace("https://nse.example/1.xml", "javascript:alert(1)").encode(), "x") == []


@pytest.mark.parametrize(
    "text", ["Thu, 24 Dec 2026 10:00:00 GMT", "2026-12-24T10:00:00", "24-Dec-2026 10:00:00"]
)
def test_dates_always_have_a_time_zone(text):
    assert when(text).tzinfo is not None


def test_only_https_addresses_are_read(tmp_path):
    (tmp_path / "feeds.txt").write_text(
        "# comment\nhttps://a.example/rss\nhttp://b.example/rss\nfile:///etc/passwd\n"
    )
    assert feeds(tmp_path / "feeds.txt") == ["https://a.example/rss"] and feeds(tmp_path / "none") == []
```


**`tests/integration/test_today.py`**

```python
"""Live prices, company accounts and headlines against a real Postgres."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from scout.common.contracts import (
    Accounts,
    CandleBatch,
    HeadlineLabel,
    Instrument,
    MinuteBatch,
    NewsItem,
    Quote,
)
from scout.common.db import make_pool
from scout.marketdata import charts, today
from scout.marketdata import repository as repo
from scout_sdk.sample import demo_candles, demo_minutes

pytestmark = pytest.mark.integration
NOW = datetime.now(UTC)


@pytest.fixture
async def pool(url):
    async with make_pool(url("marketdata")) as p:
        await repo.upsert_instruments(
            p, [Instrument(symbol=s, instrument_token=i) for i, s in enumerate("AB")]
        )
        async with p.connection() as c:
            await c.execute("truncate quotes, accounts, news, minutes, candles, features")
        yield p


def quote(symbol="A", price=100.0, ago=0):
    return Quote(symbol=symbol, price=price, previous_close=99, at=NOW - timedelta(minutes=ago))


async def test_the_newest_price_wins_whatever_the_order(pool):
    assert await today.put_quotes(pool, [quote(price=101), quote("UNKNOWN")]) == 1
    await today.put_quotes(pool, [quote(price=90, ago=2)])
    assert [q["price"] for q in await today.quotes(pool)] == [101]


async def test_old_prices_are_not_live(pool):
    await today.put_quotes(pool, [quote(ago=11)])
    assert await today.quotes(pool) == []


async def test_accounts_of_two_files_are_joined(pool):
    await today.put_accounts(
        pool, [Accounts(symbol="A", source="one.csv", data={"acc_pe": 20, "acc_roe_pct": 9})]
    )
    await today.put_accounts(pool, [Accounts(symbol="A", source="two.csv", data={"acc_pe": 21})])
    (a,) = await today.accounts(pool)
    assert a["data"] == {"acc_pe": 21, "acc_roe_pct": 9} and a["source"] == "two.csv"


async def test_news_is_stored_once_and_forgotten(pool):
    item = {"symbol": "A", "title": "Board meeting", "url": "https://example.com/1", "source": "test"}
    items = [NewsItem(**item, published=NOW), NewsItem(**item, published=NOW)]
    assert await today.put_news(pool, items) == 1 and await today.put_news(pool, items) == 0
    await today.put_news(pool, [NewsItem(**item | {"title": "Old one"}, published=NOW - timedelta(days=91))])
    assert [n["title"] for n in await today.news(pool, ["A", "B"], 90)] == ["Board meeting"]


async def test_each_headline_is_read_once(pool):
    def item(n, days=0):
        return NewsItem(symbol="A", title=f"Headline {n}", url=f"https://example.com/{n}", source="t",
                        published=NOW - timedelta(days=days))  # fmt: skip

    await today.put_news(pool, [item(1), item(2, days=1), item(3, days=40)])
    unread = await today.unread_news(pool, 40)
    assert [n["title"] for n in unread] == ["Headline 1", "Headline 2"]  # the old one is not worth a call
    await today.label_news(pool, [HeadlineLabel(id=unread[0]["id"], kind="results", serious=False)])
    assert [n["title"] for n in await today.unread_news(pool, 40)] == ["Headline 2"]
    await today.put_news(pool, [item(1)])  # imported again: the label stays
    first, second, _ = await today.news(pool, ["A"], 90)
    assert (first["kind"], first["serious"], second["kind"]) == ("results", False, None)


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///etc/passwd", 'https://x.y/"onclick'])
def test_links_that_could_do_harm_are_refused(url):
    with pytest.raises(ValidationError):
        NewsItem(symbol="A", title="abc", url=url, source="t", published=NOW)


# ---------- graphs ----------
DAY = datetime(2026, 12, 24, 11, 2, tzinfo=charts.IST)


def live(price, minutes=0, symbol="A", trading=True):
    return Quote(
        symbol=symbol, price=price, previous_close=99, at=DAY + timedelta(minutes=minutes), trading=trading
    )


async def test_live_prices_build_the_graph_of_today(pool):
    for q in (
        live(100),
        live(104, 1),
        live(98, 2),
        live(101, 4),
        live(5, 5, trading=False),
        live(9, symbol="UNKNOWN"),
    ):
        await charts.add_live(pool, [q])
    p = (await charts.chart(pool, "A", "1d"))["points"]
    assert (p["t"], p["o"], p["h"], p["l"], p["c"]) == (
        ["2026-12-24T11:00", "2026-12-24T11:05"],
        [100, 101],
        [104, 101],
        [98, 101],
        [98, 101],
    )
    assert p["v"] == [None, None]


async def test_the_real_prices_replace_the_live_ones(pool):
    await charts.add_live(pool, [live(100), live(500, 5)])
    assert (await repo.sync_state(pool))[0]["last_minute"] is None  # live prices do not count as complete
    rows = demo_candles(1, DAY.date(), 400)
    await repo.ingest(pool, CandleBatch(symbol="A", mode="replace", candles=rows))
    bars = demo_minutes(rows)
    batch = MinuteBatch(symbol="A", first=rows[-5][0], last=rows[-1][0], bars=bars)
    assert await charts.put_minutes(pool, batch) == 375
    await charts.add_live(pool, [live(9999)])  # a late live price changes nothing any more
    v = await charts.chart(pool, "A", "1d")
    assert len(v["points"]["t"]) == 76 and max(v["points"]["h"]) < 9999 and v["price"] == rows[-1][4]
    assert (await repo.sync_state(pool))[0]["last_minute"].astimezone(charts.IST).date() == DAY.date()
    assert await charts.chart(pool, "UNKNOWN", "1d") is None


async def test_old_minutes_are_removed(pool):
    old = DAY - timedelta(days=30)
    for day in (old, DAY):
        bar = (day, 1, 1, 1, 1, 1)
        await charts.put_minutes(pool, MinuteBatch(symbol="A", first=day.date(), last=day.date(), bars=[bar]))
    async with pool.connection() as c:
        assert (await (await c.execute("select count(*) as n from minutes")).fetchone())["n"] == 1
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_advice.py tests/unit/test_live.py tests/unit/test_accounts.py tests/unit/test_news.py
```
