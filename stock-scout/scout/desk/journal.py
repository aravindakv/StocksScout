"""What the desk has sent, in a small database file on your computer.

The entry is written BEFORE the order is sent, under a tag that depends only on plan and line. A
second attempt for the same line fails here, whatever happened in between: a double click, a crash,
or two desks.
"""

import hashlib
import pathlib
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from typing import Any

from scout.desk.kite_trade import Order, Stop


def tag_for(plan_id: str, line: int) -> str:
    return "ss" + hashlib.sha256(f"{plan_id}:{line}".encode()).hexdigest()[:16]


class AlreadySent(Exception):
    pass


class Journal:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as db, db:
            db.execute(
                """create table if not exists orders (
                     tag text primary key, plan_id text not null, line integer not null, day text not null,
                     symbol text not null, quantity integer not null, limit_price text not null,
                     state text not null, order_id text, message text not null default '',
                     kind text not null default 'buy', trigger_price text)"""
            )

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("pragma synchronous = full")  # on disk before we go on
        return db

    def begin(
        self, plan_id: str, line: int, o: Order | Stop, day: date, day_limit: Decimal, kind: str = "buy"
    ) -> None:
        """Notes the intention. Checks the day's total in the same step, so two desks cannot both pass.
        A stop-loss has no daily limit: it only acts if the price falls."""
        with closing(self._open()) as db:
            db.isolation_level = None
            db.execute("begin immediate")
            try:
                if kind != "stop" and self._total(db, day, kind) + o.value > day_limit:
                    raise ValueError(f"the limit of ₹{day_limit:,} a day would be exceeded")
                trigger = str(o.trigger) if isinstance(o, Stop) else None
                db.execute(
                    "insert into orders (tag, plan_id, line, day, symbol, quantity, limit_price, state, kind, "
                    "trigger_price) values (?, ?, ?, ?, ?, ?, ?, 'sending', ?, ?)",
                    (
                        o.tag,
                        plan_id,
                        line,
                        day.isoformat(),
                        o.symbol,
                        o.quantity,
                        str(o.limit),
                        kind,
                        trigger,
                    ),
                )
                db.execute("commit")
            except sqlite3.IntegrityError:
                db.execute("rollback")
                raise AlreadySent(f"{o.symbol} was sent before") from None
            except BaseException:
                db.execute("rollback")
                raise

    def update(self, tag: str, state: str, order_id: str | None = None, message: str = "") -> None:
        with closing(self._open()) as db, db:
            db.execute(
                "update orders set state = ?, order_id = coalesce(?, order_id), message = ? where tag = ?",
                (state, order_id, message[:500], tag),
            )

    @staticmethod
    def _total(db: sqlite3.Connection, day: date, kind: str) -> Decimal:
        rows = db.execute(
            "select quantity, limit_price from orders where day = ? and kind = ? "
            "and state not in ('rejected', 'cancelled')",
            (day.isoformat(), kind),
        )
        return sum((Decimal(r["limit_price"]) * r["quantity"] for r in rows), Decimal(0))

    def total(self, day: date, kind: str = "buy") -> Decimal:
        """The value of everything bought or sold from here on that day."""
        with closing(self._open()) as db:
            return self._total(db, day, kind)

    def being_sold(self, day: date) -> dict[str, int]:
        """Shares in sales of the day that Kite may not have taken off the holdings yet."""
        with closing(self._open()) as db:
            rows = db.execute(
                "select symbol, sum(quantity) as n from orders where day = ? and kind = 'sell' "
                "and state in ('sending', 'submitted', 'unknown') group by symbol",
                (day.isoformat(),),
            )
            return {r["symbol"]: r["n"] for r in rows}

    def unfinished(self) -> list[dict[str, Any]]:
        with closing(self._open()) as db:
            rows = db.execute(
                "select * from orders where state in ('sending', 'submitted', 'unknown', 'active') order by rowid"
            )
            return [dict(r) for r in rows]

    def recent(self) -> list[dict[str, Any]]:
        with closing(self._open()) as db:
            return [dict(r) for r in db.execute("select * from orders order by rowid desc limit 50")]
