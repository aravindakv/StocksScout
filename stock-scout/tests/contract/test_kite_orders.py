"""Does the installed `kite` send an order exactly as it was confirmed? The orders go to the imitation."""

import json
from decimal import Decimal

import pytest

from scout.collector.kite_cli import KiteError, LoginRequired
from scout.desk import kite_trade
from scout.desk.kite_trade import Order, Owned, Stop, TradingKite, Unknown
from tests.contract.imitation import BINARY, NEEDS_KITE, Api

pytestmark = NEEDS_KITE
BUY = Order("INFY", 3, Decimal("1080.5"), "ss0123456789abcdef", "regular")


@pytest.fixture
def trading(kite):
    return TradingKite(BINARY)


def test_dry_run_sends_nothing(trading):
    assert trading.place(BUY, live=False) is None
    assert Api.orders == [] and Api.seen == []


def test_live_order_reaches_kite_with_exactly_these_fields(trading):
    assert trading.place(BUY, live=True) == "151220000000000"
    assert Api.orders == [{
        "path": "/orders/regular", "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "BUY", "order_type": "LIMIT",
        "quantity": "3", "product": "CNC", "price": "1080.5", "validity": "DAY", "tag": "ss0123456789abcdef",
    }]  # fmt: skip


def test_after_market_order_uses_its_own_address(trading):
    trading.place(Order("M&M", 1, Decimal(3000), "ss0123456789abcdef", "amo"), live=True)
    assert Api.orders[0]["path"] == "/orders/amo" and Api.orders[0]["tradingsymbol"] == "M&M"


def test_rejection_is_final_and_a_server_error_is_unknown(trading):
    Api.status, Api.error = 400, "InputException"
    with pytest.raises(KiteError) as exc:
        trading.place(BUY, live=True)
    assert not isinstance(exc.value, Unknown)
    Api.status, Api.error = 503, "NetworkException"
    with pytest.raises(Unknown):
        trading.place(BUY, live=True)
    assert len(Api.orders) == 2  # one request each: orders are never repeated


def test_timeout_is_unknown_and_not_repeated(trading, monkeypatch):
    real = kite_trade.subprocess.run
    monkeypatch.setattr(kite_trade.subprocess, "run", lambda *a, **kw: real(*a, **(kw | {"timeout": 1})))
    Api.hang = 2
    with pytest.raises(Unknown, match="in time"):
        trading.place(BUY, live=True)
    assert len(Api.orders) == 1


def test_no_session(trading, monkeypatch):
    monkeypatch.delenv("KITE_ACCESS_TOKEN")
    with pytest.raises(LoginRequired):
        trading.place(BUY, live=True)


def test_figures_for_the_review(trading, tmp_path):
    row = {"instrument_token": 408065, "tradingsymbol": "INFY", "name": "INFOSYS", "exchange": "NSE", "expiry": None,
           "strike": None, "tick_size": 0.1, "lot_size": 1, "instrument_type": "EQ", "segment": "NSE"}  # fmt: skip
    (tmp_path / "kite").mkdir()
    (tmp_path / "kite" / "instruments.json").write_text(json.dumps([row]))
    assert trading.last_prices(["INFY"]) == {"INFY": Decimal("1074.35")}
    assert trading.cash() == Decimal("99725.05")
    assert trading.tick_size("INFY") == Decimal("0.1") and trading.tick_size("DEMO01") is None
    assert trading.charges([BUY]) == Decimal("1.5")
    assert trading.orders_by_tag()["ss0123456789abcdef"]["status"] == "COMPLETE"


def test_a_sale_differs_only_in_its_direction(trading):
    trading.place(Order("INFY", 3, Decimal("1080.5"), "ss0123456789abcdef", "regular", "SELL"), live=True)
    assert Api.orders[0]["transaction_type"] == "SELL" and Api.orders[0]["order_type"] == "LIMIT"


STOP = Stop("INFY", 3, Decimal("970.5"), Decimal("951"), Decimal("1075"), "ss0123456789abcdef")


def test_a_stop_loss_reaches_kite_with_exactly_these_fields(trading):
    assert trading.place_stop(STOP, live=False) is None and Api.orders == []
    assert trading.place_stop(STOP, live=True) == "123"
    (sent,) = Api.orders
    assert sent["path"] == "/gtt/triggers" and sent["type"] == "single"
    assert json.loads(sent["condition"]) == {
        "exchange": "NSE", "tradingsymbol": "INFY", "trigger_values": [970.5], "last_price": 1075.0,
    }  # fmt: skip
    assert json.loads(sent["orders"]) == [{
        "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "SELL", "quantity": 3, "order_type": "LIMIT",
        "product": "CNC", "price": 951.0,
    }]  # fmt: skip


def test_a_lost_stop_loss_is_unknown(trading):
    Api.status, Api.error = 503, "NetworkException"
    with pytest.raises(Unknown):
        trading.place_stop(STOP, live=True)
    assert len(Api.orders) == 1


def test_holdings_and_triggers_are_read_correctly(trading):
    assert trading.owned() == {"AARON": Owned(1, 1)}  # not the 1,000 shares bought with borrowed money
    assert trading.triggers() == [
        {
            "id": "105099",
            "symbol": "RAIN",
            "status": "triggered",
            "trigger": Decimal("93.7"),
            "quantity": 7,
            "problem": "Not authorised",
        }
    ]
