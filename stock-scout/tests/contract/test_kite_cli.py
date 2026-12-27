"""Do our read commands fit the installed version of `kite`?"""

import json
from datetime import date

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from tests.contract.imitation import NEEDS_KITE, Api

pytestmark = NEEDS_KITE


def test_candles(kite):
    assert kite.daily_candles(408065, date(2026, 12, 1), date(2026, 12, 17)) == [
        ("2026-12-17", 100, 110, 95, 105.5, 1000)
    ]
    path, query = Api.seen[-1]
    assert path == "/instruments/historical/408065/day"
    assert query["from"] == ["2026-12-01 00:00:00"] and query["to"] == ["2026-12-17 23:59:59"]


def test_candles_of_five_minutes(kite):
    got = kite.minute_candles(408065, date(2026, 12, 7), date(2026, 12, 17))
    assert [g[0] for g in got] == ["2026-12-17T09:15:00+05:30", "2026-12-17T09:20:00+05:30"]
    assert Api.seen[-1][0] == "/instruments/historical/408065/5minute"


def test_holdings_and_session_check(kite):
    assert kite.holdings()[0]["quantity"] == 1001
    kite.check_session()


def test_instrument_list(kite, tmp_path):
    """The list comes from a fixed public address, so a prepared cache file takes its place."""
    row = {"instrument_token": 408065, "tradingsymbol": "INFY", "name": "INFOSYS", "exchange": "NSE", "expiry": None,
           "strike": None, "tick_size": 0.05, "lot_size": 1, "instrument_type": "EQ", "segment": "NSE"}  # fmt: skip
    (tmp_path / "kite").mkdir()
    (tmp_path / "kite" / "instruments.json").write_text(
        json.dumps([row, row | {"exchange": "BSE", "segment": "BSE"}])
    )
    assert list(kite.nse_equities()) == ["INFY"]


def test_expired_session_asks_for_a_login(kite):
    Api.status, Api.error = 403, "TokenException"
    with pytest.raises(LoginRequired):
        kite.holdings()
    assert len(Api.seen) == 1  # not retried


def test_no_session_asks_for_a_login(kite, monkeypatch):
    monkeypatch.delenv("KITE_ACCESS_TOKEN")
    with pytest.raises(LoginRequired):
        kite.holdings()


def test_rate_limit_is_retried(kite):
    Api.status, Api.error = 429, "NetworkException"
    with pytest.raises(KiteError):
        kite.holdings()
    assert len(Api.seen) == 2


def test_live_prices(kite):
    assert kite.quotes(["INFY", "NEW"]) == [
        {"symbol": "INFY", "price": 1075, "previous_close": 1075.8, "open": 1085.8}
    ]
