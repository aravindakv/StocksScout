"""Sector and size of each stock, to spread the money.

Sector: the column "Industry" of data/universe.csv. The lists of NSE Indices have it already.
Size: AMFI, the association of the Indian fund houses, ranks all listed companies twice a year. The
first 100 are large caps, the next 150 mid caps, all others small caps. Funds must use this list.
The same list says which of the many papers at NSE are companies, and which are funds or bonds.
"""

import csv
import pathlib
import re
from typing import Any

import openpyxl

SIZES = pathlib.Path("data/sizes.csv")


class ListProblem(Exception):
    """The file cannot be used. The message says why."""


def sectors(universe: pathlib.Path) -> dict[str, str]:
    with universe.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    found = {r["Symbol"].strip(): (r.get("Industry") or r.get("Sector") or "").strip() for r in rows}
    return {s: name[:80] for s, name in found.items() if len(name) >= 2}


def sizes(path: pathlib.Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8-sig") as f:
        return {r["Symbol"].strip(): r["Size"].strip() for r in csv.DictReader(f)}


def known(
    universe: pathlib.Path, listed: set[str], size_file: pathlib.Path | None = None
) -> list[dict[str, Any]]:
    of, size = sectors(universe), sizes(size_file or SIZES)
    return [
        {"symbol": s, "sector": of.get(s), "size": size.get(s)}
        for s in sorted(listed)
        if s in of or s in size
    ]


def read_amfi(path: pathlib.Path) -> dict[str, str]:
    """NSE symbol -> Large, Mid or Small, from AMFI's Excel file."""
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with the file, it is not usable
        raise ListProblem(f"{path.name} is not a readable Excel file ({type(exc).__name__})") from None
    symbol = size = None
    found: dict[str, str] = {}
    for row in book.worksheets[0].iter_rows(values_only=True):
        cells = [re.sub(r"\s+", " ", str(c)).strip() if c is not None else "" for c in row]
        if symbol is None or size is None:
            low = [c.lower() for c in cells]
            symbol = next((i for i, c in enumerate(low) if c.startswith("nse symbol")), None)
            size = next((i for i, c in enumerate(low) if c.startswith("categori")), None)
            continue
        name = cells[size].split(" ")[0].title() if size < len(cells) else ""
        if name in ("Large", "Mid", "Small") and re.fullmatch(r"[A-Z0-9&\-]{2,30}", cells[symbol]):
            found[cells[symbol]] = name
    book.close()
    count = {n: list(found.values()).count(n) for n in ("Large", "Mid", "Small")}
    # A few companies are listed on BSE only, so fewer than 100 and 150 are normal.
    if not 80 <= count["Large"] <= 100 or not 120 <= count["Mid"] <= 150 or not count["Small"]:
        raise ListProblem(f"{path.name} does not look like AMFI's list: it has {count}")
    return found


def write_sizes(found: dict[str, str], path: pathlib.Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Symbol", "Size"])
        w.writerows(found.items())  # AMFI's order: the most valuable company first


def in_order(symbols: set[str], mine: list[str], size_file: pathlib.Path | None = None) -> list[str]:
    """Your own list first, then the largest companies, so that what matters most is there soonest."""
    ranked = [*mine, *sizes(size_file or SIZES)]
    return [s for s in dict.fromkeys(ranked) if s in symbols] + sorted(symbols - set(ranked))
