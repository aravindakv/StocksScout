"""The screener service through its own API, with a real Postgres and a stand-in for market data."""

import json
import os

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused")

from scout.common.db import make_pool  # noqa: E402
from scout.common.resilience import UpstreamError  # noqa: E402
from scout.screener import app as service  # noqa: E402
from scout_sdk import FIELDS  # noqa: E402
from tests.helpers import catalogue, cross_section  # noqa: E402
from tests.samples import END, demo_frames  # noqa: E402

pytestmark = pytest.mark.integration


class Market:
    def __init__(self):
        frame = cross_section(demo_frames(40, 700)).reset_index(names="symbol")
        self.rows = json.loads(frame[["symbol", "name", *FIELDS]].to_json(orient="records"))
        self.down = False
        self.quotes, self.accounts, self.news = [], [], []
        self.months, self.month_ends_asked = ["2026-01-30", "2026-02-27", "2026-03-31", "2026-04-30"], 0

    async def request(self, _, path, **kw):
        if self.down:
            raise UpstreamError("marketdata", None, "down")
        if path == "/v1/today":
            return {"quotes": self.quotes, "accounts": self.accounts}
        if path == "/v1/holdings":
            return [{"symbol": "DEMO01", "quantity": 10, "average_price": 100, "last_price": 100}]
        if path == "/v1/news":
            return [n for n in self.news if n["symbol"] in kw["params"]["symbol"]]
        if path == "/v1/features/month-ends":
            self.month_ends_asked += 1
            return self.months
        return {"as_of": END.isoformat(), "rows": self.rows}


@pytest.fixture
async def api(url, monkeypatch):
    market = Market()
    async with make_pool(url("screener")) as pool:
        async with pool.connection() as c:
            await c.execute("truncate runs, custom_strategies")
        monkeypatch.setattr(service, "pool", pool)
        monkeypatch.setattr(service, "market", market)
        monkeypatch.setattr(service, "snapshot", service.Snapshot())
        monkeypatch.setattr(service, "history", service.History())
        monkeypatch.setattr(service.plugins, "current", catalogue())
        headers = {"x-internal-token": service.settings.internal_token}
        transport = httpx.ASGITransport(service.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://screener", headers=headers) as c:
            c.market, c.pool = market, pool
            yield c


async def test_a_screen_is_answered_and_recorded(api):
    r = (await api.post("/v1/screens", json={"strategy_id": "momentum_12_1"})).json()
    assert r["matched"] == len(r["rows"]) > 0 and not r["stale"]
    async with api.pool.connection() as c:
        row = await (await c.execute("select strategy_id, symbols from runs")).fetchone()
    assert row["strategy_id"] == "momentum_12_1" and row["symbols"] == [x["symbol"] for x in r["rows"]]


async def test_a_combination_can_be_saved_run_and_deleted(api):
    parts = [{"strategy_id": "momentum_12_1", "weight": 2}, {"strategy_id": "low_volatility_trend"}]
    body = {"name": "Strong and calm", "parts": parts, "need": 1}
    saved = await api.post("/v1/custom-strategies", json=body)
    assert saved.json() == {"id": "custom_strong_and_calm"}
    assert (await api.post("/v1/custom-strategies", json=body)).status_code == 409
    r = (await api.post("/v1/screens", json={"strategy_id": "custom_strong_and_calm"})).json()
    assert r["strategy_name"] == "Strong and calm" and [p["weight"] for p in r["parts"]] == [2, 1]
    assert (await api.delete("/v1/custom-strategies/custom_strong_and_calm")).status_code == 200


async def test_without_market_data_the_last_copy_is_used_and_marked(api):
    api.market.down = True
    assert (await api.post("/v1/screens", json={"strategy_id": "golden_cross"})).status_code == 502
    api.market.down = False
    await api.post("/v1/screens", json={"strategy_id": "golden_cross"})
    api.market.down = True
    service.snapshot.expire()
    assert (await api.post("/v1/screens", json={"strategy_id": "golden_cross"})).json()["stale"] is True


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"strategy_id": "nope"}, 404),
        ({"strategy_id": "golden_cross", "params": {"within_sessions": -5}}, 422),
        ({"strategy_id": "golden_cross", "extra_rules": [{"field": "nope", "op": "<", "value": 1}]}, 422),
    ],
)
async def test_mistakes_are_explained(api, body, status):
    r = await api.post("/v1/screens", json=body)
    assert r.status_code == status and r.json()["detail"]


async def test_live_prices_and_accounts_can_be_criteria_but_not_in_the_backtest(api):
    rule = {"field": "live_change_pct", "op": ">", "value": 1}
    body = {"strategy_id": "volume_surge", "params": {"min_vol_ratio": 0.01, "min_change_pct": 0}}
    r = await api.post("/v1/screens", json=body | {"extra_rules": [rule]})
    assert r.status_code == 422 and "scripts/live.sh" in r.json()["detail"]
    hit = (await api.post("/v1/screens", json=body)).json()["rows"][0]["symbol"]
    api.market.quotes = [{"symbol": hit, "price": 105, "previous_close": 100, "open": 101}]
    api.market.accounts = [{"symbol": hit, "data": {"acc_pe": 12}}]
    service.snapshot.today_loaded = float("-inf")
    pe = {"field": "acc_pe", "op": "<", "value": 20}
    r = (await api.post("/v1/screens", json=body | {"extra_rules": [rule, pe]})).json()
    assert [x["symbol"] for x in r["rows"]] == [hit]
    assert r["rows"][0]["metrics"]["live_change_pct"] == 5 and r["rows"][0]["metrics"]["acc_pe"] == 12
    r = await api.post("/v1/backtests", json=body | {"extra_rules": [pe]})
    assert r.status_code == 422 and "looking into the future" in r.json()["detail"]


async def test_live_prices_disappear_when_market_data_is_down(api):
    api.market.quotes = [{"symbol": "DEMO02", "price": 105, "previous_close": 100, "open": 101}]
    frame, _, _ = await service.snapshot.get()
    assert frame.at["DEMO02", "live_price"] == 105
    api.market.down = True
    service.snapshot.today_loaded = float("-inf")
    frame, _, _ = await service.snapshot.get()
    assert frame["live_price"].isna().all()


async def test_suggestions(api):
    r = (await api.post("/v1/advice", json={"scope": "best", "limit": 5, "min_turnover_cr": 0})).json()
    assert len(r["rows"]) == 5 and [x["score"] for x in r["rows"]] == sorted(
        (x["score"] for x in r["rows"]), reverse=True
    )
    assert any("SEBI" in n for n in r["notes"]) and any("only prices" in n for n in r["notes"])
    mine = (await api.post("/v1/advice", json={"scope": "holdings"})).json()["rows"]
    assert [x["symbol"] for x in mine] == ["DEMO01"] and mine[0]["held"]["quantity"] == 10
    assert mine[0]["suggestion"] in ("Keep", "Look closer", "Consider selling")


async def test_the_rules_can_be_tested_on_the_past(api):
    r = await api.post("/v1/advice/backtest")
    assert r.status_code == 200 and r.json()["months"] == 3


async def test_chosen_stocks_on_the_past(api):
    body = {"strategy_id": "volume_surge", "params": {"min_vol_ratio": 0.01, "min_change_pct": 0}}
    r = await api.post(
        "/v1/backtests/stocks", json=body | {"symbols": ["DEMO01", "NOPE"], "min_turnover_cr": 0}
    )
    assert r.status_code == 422 and "less than a year" in r.json()["detail"]  # only four months
    api.market.months = [f"{2023 + m // 12}-{m % 12 + 1:02d}-28" for m in range(24)]
    service.history.loaded = float("-inf")
    r = await api.post(
        "/v1/backtests/stocks", json=body | {"symbols": ["DEMO01", "NOPE"], "min_turnover_cr": 0}
    )
    assert r.status_code == 200, r.text
    assert [x["symbol"] for x in r.json()["not_tested"]] == ["NOPE"] and r.json()["stocks"][0][
        "months_tested"
    ] == 24
    pe = {"field": "acc_pe", "op": "<", "value": 20}
    r = await api.post("/v1/backtests/stocks", json=body | {"symbols": ["DEMO01"], "extra_rules": [pe]})
    assert r.status_code == 422 and "looking into the future" in r.json()["detail"]
    r = await api.post("/v1/advice/backtest/stocks", json={"symbols": ["DEMO01"]})
    assert r.status_code == 200 and "Price rules" in r.json()["strategy_name"]


async def test_history_is_loaded_once(api):
    for _ in range(3):
        assert (await api.post("/v1/backtests", json={"strategy_id": "golden_cross"})).status_code == 200
    assert api.market.month_ends_asked == 1
