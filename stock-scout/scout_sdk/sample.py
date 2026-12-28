"""Invented stocks for development and tests. None of them exists, and the prices mean nothing."""

from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

Candle = tuple[str, float, float, float, float, int]
DemoStock = tuple[str, str, int, list[Candle]]


def demo_candles(seed: int, end: date, sessions: int = 1600) -> list[Candle]:
    """A random walk whose drift and volatility change every few months, so all strategies find something."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end=end, periods=sessions)
    regimes = int(np.ceil(sessions / 90))
    drift = np.repeat(rng.normal(0.0004, 0.0016, regimes), 90)[:sessions]
    vol = np.repeat(rng.uniform(0.008, 0.026, regimes), 90)[:sessions]
    close = rng.uniform(80, 3000) * np.exp(np.cumsum(drift + vol * rng.standard_normal(sessions)))
    open_ = np.r_[close[0], close[:-1]] * np.exp(rng.normal(0, 0.003, sessions))
    high = np.maximum(open_, close) * (1 + rng.exponential(0.006, sessions))
    low = np.minimum(open_, close) * (1 - rng.exponential(0.006, sessions))
    volume = rng.lognormal(13.5, 0.5, sessions) * (1 + 40 * np.abs(close / open_ - 1))
    return [
        (f"{d:%Y-%m-%d}", round(o, 2), round(h, 2), round(lo, 2), round(c, 2), int(v))
        for d, o, h, lo, c, v in zip(days, open_, high, low, close, volume, strict=True)
    ]


def demo_universe(end: date, count: int = 60, sessions: int = 1600) -> list[DemoStock]:
    return [
        (
            f"DEMO{i:02d}",
            f"Demo Company {i:02d} (invented)",
            900_000 + i,
            demo_candles(1000 + i, end, sessions),
        )
        for i in range(1, count + 1)
    ]


def demo_minutes(candles: list[Candle], days: int = 5) -> list[Candle]:
    """Steps of five minutes for the last days, which begin and end like the candles of those days."""
    bars: list[Candle] = []
    for day, o, h, lo, c, v in candles[-days:]:
        rng = np.random.default_rng(int(o * 100))
        steps = rng.standard_normal(75).cumsum()
        steps -= np.linspace(0, steps[-1], 75)  # back to zero at the end, so the day closes where it should
        path = np.linspace(o, c, 76)
        path[1:] = np.clip(path[1:] + steps / (np.abs(steps).max() or 1) * (h - lo) * 0.45, lo, h)
        starts = pd.date_range(f"{day} 09:15", periods=75, freq="5min", tz="Asia/Kolkata")
        share = rng.dirichlet(np.linspace(2, 1, 75)) * v
        for i, at in enumerate(starts):
            a, b = float(path[i]), float(path[i + 1])
            top, low = min(h, max(a, b) * 1.0005), max(lo, min(a, b) * 0.9995)
            bars.append(
                (at.isoformat(), round(a, 2), round(top, 2), round(low, 2), round(b, 2), int(share[i]))
            )
    return bars


def demo_holdings(universe: list[DemoStock]) -> list[dict[str, Any]]:
    return [
        {
            "symbol": s,
            "quantity": 10 * (i + 1),
            "average_price": round(c[-1][4] * 0.9, 2),
            "last_price": c[-1][4],
        }
        for i, (s, _, _, c) in enumerate(universe[:4])
    ]


DEMO_SECTORS = (
    "Financial Services",
    "Information Technology",
    "Healthcare",
    "Power",
    "Consumer Durables",
    "Chemicals",
)


def demo_classes(universe: list[DemoStock]) -> list[dict[str, str]]:
    """Invented sectors and sizes: the first third is large, the next mid, the rest small."""
    third = max(1, len(universe) // 3)
    return [
        {"symbol": s, "sector": DEMO_SECTORS[i % 6], "size": ("Large", "Mid", "Small")[min(i // third, 2)]}
        for i, (s, _, _, _) in enumerate(universe)
    ]


def demo_trades(universe: list[DemoStock]) -> list[dict[str, Any]]:
    """Purchases behind the invented holdings, one of each kind: held for more than a year; long-term in
    about a month; half and half. The fourth holding has none, as if a file were missing."""
    out = []
    for h, ages in zip(demo_holdings(universe), ((500,), (335,), (500, 100), ()), strict=False):
        end = date.fromisoformat(next(c for s, _, _, c in universe if s == h["symbol"])[-1][0])
        out += [
            {
                "trade_id": f"{h['symbol']}-{n}", "symbol": h["symbol"], "day": f"{end - timedelta(days=age)}",
                "side": "buy", "quantity": h["quantity"] / len(ages), "price": h["average_price"],
            }
            for n, age in enumerate(ages)
        ]  # fmt: skip
    return out


def candle_frame(rows: list[Candle]) -> pd.DataFrame:
    """Candles in the form that field scripts receive."""
    frame = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("date")))
    return frame
