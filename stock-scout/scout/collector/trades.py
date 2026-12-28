"""Your own trades, from the tradebook of Zerodha Console: Reports, Tradebook, segment Equity, CSV.

One file covers at most a year, so download one for each year since your first purchase. Reading a file
twice does no harm. Only the date, the number of shares and the price are used, for the tax.
"""

import csv
import pathlib
import re
from datetime import date
from typing import Any

NEEDED = {"symbol", "trade_date", "segment", "trade_type", "quantity", "price", "trade_id"}
SERIES = re.compile(r"-(BE|BZ|BL|SM|ST|T0)$")  # INFY-BE is the same share as INFY


class TradebookProblem(Exception):
    """The file cannot be used. The message says why."""


def read(path: pathlib.Path) -> list[dict[str, Any]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        reader.fieldnames = [re.sub(r"\W+", "_", h.strip().lower()) for h in reader.fieldnames or []]
        if missing := NEEDED - set(reader.fieldnames):
            raise TradebookProblem(
                f"the columns {', '.join(sorted(missing))} are missing. Is this the CSV of the tradebook?"
            )
        out = []
        for n, r in enumerate(reader, 2):
            if r["segment"].strip().upper() != "EQ":
                continue
            try:
                out.append(
                    {
                        "trade_id": r["trade_id"].strip(),
                        "symbol": SERIES.sub("", r["symbol"].strip().upper()),
                        "day": str(date.fromisoformat(r["trade_date"].strip()[:10])),
                        "side": r["trade_type"].strip().lower(),
                        "quantity": float(r["quantity"]),
                        "price": float(r["price"]),
                    }
                )
            except ValueError as exc:
                raise TradebookProblem(
                    f"line {n} cannot be read ({exc}). Use the file as downloaded: a spreadsheet program changes dates"
                ) from None
    if not out:
        raise TradebookProblem("there are no trades of the segment EQ in it")
    return out
