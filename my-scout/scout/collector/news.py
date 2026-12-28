"""Reads headlines from RSS and Atom files and finds the company they belong to.

Files that you saved in your browser always work. Addresses in data/feeds.txt are fetched as well.
Add only feeds that are offered for automatic reading. The one of the National Stock Exchange has its
own program, scripts/download.sh news, which asks once an hour at most.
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
