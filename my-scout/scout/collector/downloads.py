"""Downloads what the web page needs beside Kite, from free services, and imports it.

scripts/download.sh news        NSE's announcements  -> data/downloads/Online_announcements.xml
scripts/download.sh accounts    company accounts     -> data/downloads/my-screen.csv
scripts/download.sh sizes       large, mid and small caps from AMFI -> data/sizes.csv
scripts/download.sh all         all three; what is still fresh is not downloaded again
scripts/download.sh accounts --show INFY    what the service knows about one stock, stores nothing

Each source is asked rarely and under this program's own name. If a site refuses, the program stops and
says so. It does not pretend to be a browser: save the file by hand then, and use scripts/import.sh.
"""

import argparse
import json
import os
import pathlib
import sys
import time
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector import classes, fundamentals
from scout.collector.imports import import_accounts, import_news
from scout.collector.sync import Scout, explain_errors, from_environment, read_universe
from scout.common.service import configure_logging

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
FOLDER = pathlib.Path("data/downloads")
UNIVERSE = pathlib.Path("data/universe.csv")
AGENT = "stock-scout/1.0 (personal use, one computer)"
NEWS_URL = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
NEWS_EVERY = timedelta(minutes=55)
SIZE_URLS = (
    "https://portal.amfiindia.com/spages/AverageMarketCapitalization{day}.xlsx",
    "https://www.amfiindia.com/Themes/Theme1/downloads/AverageMarketCapitalization{day}.xlsx",
)
SIZE_EVERY = timedelta(days=1)  # AMFI publishes in January and July; until then, ask once a day at most
MAX_BYTES = 20_000_000


class DownloadProblem(Exception):
    """Nothing was downloaded. The message says why."""


def fetch(url: str, client: httpx.Client) -> bytes | None:
    """The content, or None if there is no such file."""
    try:
        with client.stream("GET", url) as r:
            if r.status_code == 404:
                return None
            if r.status_code != 200:
                raise DownloadProblem(
                    f"{r.url.host} answered {r.status_code}. Open the address in your browser and save the file"
                )
            parts, size = [], 0
            for part in r.iter_bytes():
                parts.append(part)
                size += len(part)
                if size > MAX_BYTES:
                    raise DownloadProblem(f"the file from {r.url.host} is larger than expected")
            return b"".join(parts)
    except httpx.HTTPError as exc:
        raise DownloadProblem(f"{httpx.URL(url).host} is not reachable ({type(exc).__name__})") from None


def new_client() -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=True, headers={"user-agent": AGENT})


def fresh(path: pathlib.Path, age: timedelta) -> bool:
    return path.exists() and time.time() - path.stat().st_mtime < age.total_seconds()


def store(path: pathlib.Path, content: bytes) -> None:
    """Either the whole new file or the old one, never half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    part.write_bytes(content)
    part.replace(path)


# ---------- announcements ----------
def news(scout: Scout, client: httpx.Client) -> int:
    path = FOLDER / "Online_announcements.xml"
    if fresh(path, NEWS_EVERY):
        log.info("still_fresh", file=str(path), hint="NSE is asked once an hour at most")
    else:
        content = fetch(NEWS_URL, client)
        if not content or b"<rss" not in content[:2000]:
            raise DownloadProblem("NSE did not send its feed. Save it with your browser instead")
        store(path, content)
        log.info("downloaded", file=str(path), kilobytes=len(content) // 1000)
    # Also a file from before: the database can be newer than the file.
    return import_news(scout, [path], pathlib.Path("data/feeds.txt"), UNIVERSE)


# ---------- sizes ----------
def half_years(today: date) -> Iterable[date]:
    """The ends of the last two half-years. The newest list appears some days after its end."""
    ends = [date(y, m, d) for y in (today.year, today.year - 1) for m, d in ((12, 31), (6, 30))]
    return [e for e in ends if e < today][:2]


def find_sizes(client: httpx.Client, today: date) -> pathlib.Path:
    """The newest list: from the folder if it is there, otherwise from AMFI."""
    for end in half_years(today):
        path = FOLDER / f"AverageMarketCapitalization{end:%d%b%Y}.xlsx"
        asked = path.with_suffix(".not-yet")
        if not path.exists():
            if fresh(asked, SIZE_EVERY):
                continue
            for url in SIZE_URLS:
                if content := fetch(url.format(day=f"{end:%d%b%Y}"), client):
                    store(path, content)
                    break
            else:
                store(asked, b"")
                log.info("not_published_yet", half_year_until=str(end))
                continue
        return path
    raise DownloadProblem(
        "AMFI's list was not found. Download the Excel file from amfiindia.com, "
        "“Categorisation of Stocks”, and import it: scripts/import.sh sizes FILE.xlsx"
    )


def sizes(scout: Scout, client: httpx.Client, today: date) -> int:
    return use_sizes(scout, find_sizes(client, today))


def try_to_get_sizes() -> None:
    """For the sync, which needs the list to know all companies. Without it, the sync goes on with yours."""
    try:
        with new_client() as client:
            classes.write_sizes(
                classes.read_amfi(find_sizes(client, datetime.now(IST).date())), classes.SIZES
            )
    except (DownloadProblem, classes.ListProblem, OSError) as exc:
        log.warning("no_list_of_companies", reason=str(exc))


def use_sizes(scout: Scout, path: pathlib.Path) -> int:
    found = classes.read_amfi(path)
    classes.write_sizes(found, classes.SIZES)
    mine = {s["symbol"] for s in scout.call("GET", "/sync-state")}
    items = classes.known(UNIVERSE, mine)
    if items:
        scout.call("PUT", "/classes", items)
    log.info(
        "sizes_imported",
        file=path.name,
        your_stocks=len([i for i in items if i["size"]]),
        size_not_known=sorted(mine - found.keys())[:20],
    )
    return 0


# ---------- accounts ----------
def accounts(
    scout: Scout, client: httpx.Client, key: str, today: date, *, older_than: int | None, budget: int,
    sleep: Callable[[float], None] = time.sleep,
) -> int:  # fmt: skip
    wanted = classes.in_order(
        {s["symbol"] for s in scout.call("GET", "/sync-state")}, read_universe(UNIVERSE)
    )
    if older_than is None:  # with more stocks than requests in a month, a quarter must be enough
        older_than = 30 if len(wanted) <= budget else 90
    memory = fundamentals.Memory(FOLDER / "accounts.json")
    api = fundamentals.IndianApi(client, key, sleep=sleep)
    due = [s for s in wanted if memory.older_than(s, today, older_than)]
    due.sort(key=memory.known)  # what was never asked comes first; otherwise the largest companies
    empty = stopped = 0
    for n, symbol in enumerate(due, 1):
        if memory.used(today) >= budget:
            log.warning("monthly_budget_used", requests=budget, left_for_next_month=len(due) - n + 1)
            break
        memory.count(today)
        try:
            company = fundamentals.read(api.stock(symbol), symbol)
        except fundamentals.NotThisCompany as exc:
            log.warning("skipped", symbol=symbol, reason=str(exc))
            memory.keep(symbol, today, None)  # asking again tomorrow would cost a request for the same answer
            continue
        except fundamentals.ServiceProblem as exc:
            log.error("stopped", reason=str(exc))
            stopped = 1
            break
        empty = 0 if company["data"] else empty + 1
        memory.keep(symbol, today, company)
        if empty == 3:  # do not spend the month's requests on answers that this program cannot read
            log.error(
                "stopped", reason="three answers without figures. See: scripts/download.sh accounts --show"
            )
            stopped = 1
            break
        if n % 25 == 0 or n == len(due):
            log.info("progress", done=n, of=len(due), requests_this_month=memory.used(today))
    path = FOLDER / "my-screen.csv"
    if not (count := fundamentals.write_screen(path, memory.companies(wanted))):
        log.warning("no_accounts", hint="nothing was stored")
        return 1
    log.info("written", file=str(path), companies=count)
    return import_accounts(scout, [path], None) or stopped


def show(client: httpx.Client, key: str, symbol: str) -> int:
    answer = fundamentals.IndianApi(client, key).stock(symbol)
    store(FOLDER / f"{symbol}.json", json.dumps(answer, indent=1, ensure_ascii=False).encode())
    company = fundamentals.read(answer, symbol)
    print(f"{company['name']}: {len(company['data'])} figures")
    for name in fundamentals.COLUMNS:
        print(f"  {name:32} {company['data'].get(name, 'not found')}")
    print(f"The whole answer is in {FOLDER / f'{symbol}.json'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("what", choices=["news", "accounts", "sizes", "all"])
    parser.add_argument("--show", metavar="SYMBOL", help="only show the accounts of one stock")
    parser.add_argument("--older-than", type=int, metavar="DAYS", help="refresh accounts after")
    parser.add_argument("--budget", type=int, default=450, help="most requests for accounts in a month")
    args = parser.parse_args()
    configure_logging("download")
    key, today = os.environ.get("INDIANAPI_KEY", "").strip(), datetime.now(IST).date()
    jobs: dict[str, Callable[[], int]] = {}
    with new_client() as client:
        if args.what in ("accounts", "all") and not key:
            hint = (
                "get a free key at https://indianapi.in and write it into .env: INDIANAPI_KEY=… "
                "(with scripts/alone.py: export INDIANAPI_KEY=…)"
            )
            if args.what == "accounts":
                sys.exit(hint)
            log.warning("accounts_skipped", hint=hint)
        if args.show:
            return show(client, key, args.show.upper())
        scout = from_environment()
        if args.what in ("sizes", "all"):
            jobs["sizes"] = lambda: sizes(scout, client, today)
        if args.what in ("accounts", "all") and key:
            jobs["accounts"] = lambda: accounts(
                scout, client, key, today, older_than=args.older_than, budget=args.budget
            )
        if args.what in ("news", "all"):
            jobs["news"] = lambda: news(scout, client)
        failed = 0
        for name, job in jobs.items():  # one source that fails does not stop the others
            try:
                failed |= job()
            except (DownloadProblem, classes.ListProblem, fundamentals.ServiceProblem) as exc:
                log.error("not_downloaded", what=name, reason=str(exc))
                failed = 1
        return failed


if __name__ == "__main__":
    explain_errors(main)
