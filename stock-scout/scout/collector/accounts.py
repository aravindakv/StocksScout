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
