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
