"""Uses the running system the way a browser does.

docker compose up -d --wait && scripts/sync.sh --demo
SCOUT_PASSWORD='your password' pytest -m e2e tests/e2e
"""

import os
import pathlib
import subprocess
import time

import httpx
import pytest

pytestmark = pytest.mark.e2e
URL = os.environ.get("SCOUT_URL", "http://localhost:8080")
HEADERS = {"x-requested-with": "stock-scout"}


class Patient(httpx.Client):
    """These tests make more than 120 requests a minute, so they wait when the rate limit says so."""

    def request(self, *args, **kwargs):
        for _ in range(8):
            r = super().request(*args, **kwargs)
            if r.status_code != 429:
                break
            time.sleep(10)
        return r


@pytest.fixture(scope="module")
def web():
    with Patient(base_url=URL, headers=HEADERS, timeout=130) as c:
        login = {"username": os.environ.get("SCOUT_USER", "admin"), "password": os.environ["SCOUT_PASSWORD"]}
        assert c.post("/api/login", json=login).status_code == 200
        yield c


def ask(web, question, **headers):
    r = web.post("/api/research", json={"question": question}, headers=headers)
    if r.status_code != 202:
        return r.json()["detail"]
    for _ in range(120):
        job = web.get(f"/api/research/{r.json()['job_id']}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.5)
    raise AssertionError("no answer in a minute")


def test_closed_without_a_session():
    for path in ("/api/strategies", "/api/holdings", "/api/ingest/sync-state"):
        assert httpx.get(URL + path).status_code == 401
    for path in ("/metrics", "/readyz", "/docs", "/openapi.json", "/static/../app.py"):
        assert httpx.get(URL + path).status_code == 404


def test_changes_need_the_request_header(web):
    r = httpx.post(URL + "/api/screens", json={"strategy_id": "golden_cross"}, cookies=dict(web.cookies))
    assert r.status_code == 403


def test_every_strategy_runs(web):
    strategies = web.get("/api/strategies").json()
    assert len([s for s in strategies if not s["custom"]]) >= 12
    for s in strategies:
        r = web.post("/api/screens", json={"strategy_id": s["id"], "min_turnover_cr": 0})
        assert r.status_code == 200 and r.json()["universe_size"] == 60, r.text


def test_the_original_request(web):
    """Stocks that did not cross the 200-day average and the all-time high."""
    r = web.post("/api/screens", json={"strategy_id": "below_200dma_and_ath", "limit": 200}).json()
    assert r["matched"] == len(r["rows"]) > 0
    for row in r["rows"]:
        m = row["metrics"]
        assert (
            m["close"] < m["sma200"] and m["sessions_below_sma200"] >= 20 and -60 <= m["pct_from_ath"] <= -20
        )


def test_custom_strategy_life_cycle(web):
    name = f"Test {time.time_ns()}"
    body = {"name": name, "rules": [{"any": [{"field": "rsi14", "op": "<", "value": 45}, {"field": "close", "op": ">", "other": "sma50"}]}]}  # fmt: skip
    created = web.post("/api/custom-strategies", json=body)
    assert created.status_code == 201
    assert web.post("/api/custom-strategies", json=body).status_code == 409
    sid = created.json()["id"]
    assert web.post("/api/screens", json={"strategy_id": sid}).json()["matched"] > 0
    assert web.delete(f"/api/custom-strategies/{sid}").status_code == 200
    assert web.post("/api/screens", json={"strategy_id": sid}).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"strategy_id": "golden_cross", "params": {"nope": 1}},
        {"strategy_id": "golden_cross", "extra_rules": [{"field": "pe_ratio", "op": "<", "value": 20}]},
        {
            "strategy_id": "golden_cross",
            "extra_rules": [{"field": "close; drop table", "op": "<", "value": 20}],
        },
        {"strategy_id": "golden_cross", "limit": 100000},
    ],
)
def test_bad_input_is_explained_not_crashed_on(web, body):
    r = web.post("/api/screens", json=body)
    assert r.status_code == 422 and r.json()["detail"]


def test_backtest(web):
    r = web.post("/api/backtests", json={"strategy_id": "momentum_12_1"})
    assert r.status_code == 200 and r.json()["months"] > 24 and r.json()["caveats"]


def test_graphs_of_every_period(web):
    seen = {}
    for r in ("1d", "5d", "1m", "6m", "1y", "5y", "all"):
        v = web.get("/api/chart/DEMO01", params={"range": r}).json()
        seen[r] = v["points"]["t"]
        assert len(seen[r]) > 15 and v["points"]["c"][-1] == v["price"], r
    assert seen["1d"][0].endswith("T09:15") and seen["1y"][0] > seen["5y"][0] > seen["all"][0]
    assert web.get("/api/chart/NOPE").status_code == 404
    assert web.get("/static/chart.js").status_code == 200


def test_the_backtest_shows_what_is_left_after_tax(web):
    body = {"strategy_id": "momentum_12_1", "min_turnover_cr": 0}
    r = web.post("/api/backtests", json=body | {"amount": 1_000_000}).json()["after_tax"]
    assert r["amount"] == 1_000_000 and r["after"]["value"] <= r["before"]["value"] and r["years"]
    refused = web.post("/api/backtests", json=body | {"sizes": ["Large"]})
    assert refused.status_code == 422 and "looking into the future" in refused.json()["detail"]


def test_sectors_and_sizes(web):
    there = web.get("/api/classes").json()
    assert sum(there["sector"].values()) == 60 and there["size"] == {"Large": 20, "Mid": 20, "Small": 20}
    body = {"strategy_id": "low_volatility_trend", "min_turnover_cr": 0, "limit": 100}
    everything = web.post("/api/screens", json=body).json()["rows"]
    large = web.post("/api/screens", json=body | {"sizes": ["Large"], "per_sector": 1}).json()["rows"]
    assert (
        large and {r["size"] for r in large} == {"Large"} and len({r["sector"] for r in large}) == len(large)
    )
    assert {r["symbol"] for r in large} <= {r["symbol"] for r in everything}


def test_the_loader_reports_to_the_page_with_its_key_only(web):
    text = pathlib.Path(".env").read_text()
    key = next(x.split("=", 1)[1] for x in text.splitlines() if x.startswith("INGEST_KEY="))
    report = {"text": "Loading prices: 1 of 2 stocks", "login": False, "busy": True}
    assert httpx.put(URL + "/api/ingest/loader", json=report).status_code == 401
    r = httpx.put(URL + "/api/ingest/loader", json=report, headers={"authorization": f"Bearer {key}"})
    assert r.status_code == 200 and web.get("/api/loader").json() == report


def test_the_tax_of_a_sale(web):
    held = {h["symbol"]: h["quantity"] for h in web.get("/api/holdings").json()}
    r = web.post("/api/tax", json={"lines": [{"symbol": s, "quantity": q} for s, q in held.items()]}).json()
    by = {x["symbol"]: x for x in r["lines"]}
    assert by["DEMO01"]["short_quantity"] == 0 and by["DEMO03"]["short_quantity"] == held["DEMO03"] / 2
    assert (
        by["DEMO02"]["wait"]["saves"] > 0 and not by["DEMO04"]["dates_known"] and r["tax_if_long"] < r["tax"]
    )


def test_chosen_stocks_on_the_past(web):
    top = web.post("/api/screens", json={"strategy_id": "momentum_12_1"}).json()["rows"]
    body = {"strategy_id": "momentum_12_1", "symbols": [r["symbol"] for r in top[:3]]}
    r = web.post("/api/backtests/stocks", json=body)
    assert r.status_code == 200, r.text
    t = r.json()
    assert len(t["stocks"]) == 3 and t["reading"] and t["prices"] == [] and len(t["horizons"]) == 3
    one = web.post("/api/backtests/stocks", json=body | {"symbols": ["DEMO01"]}).json()
    assert len(one["prices"]) > 24 and one["stocks"][0]["symbol"] == "DEMO01"
    assert web.post("/api/backtests/stocks", json=body | {"symbols": ["NOPE"]}).status_code == 422
    assert web.post("/api/advice/backtest/stocks", json={"symbols": ["DEMO01"]}).status_code == 200


def test_agents_answer_and_leave_a_trail(web):
    job = ask(web, "Which stocks did not cross the 200 day moving average and all time high?")
    assert job["status"] == "done" and job["result"]["screen"]["strategy_id"] == "below_200dma_and_ath"
    assert job["result"]["stocks"] and job["result"]["disclaimer"]
    assert [m["sender"] for m in job["messages"]][:3] == ["guard", "planner", "screener"]


def test_agents_refuse(web):
    assert "cannot place" in ask(web, "buy 10 shares of INFY for me")
    assert "password" in ask(web, "my password is hunter2, find stocks")
    assert ask(web, "what is the weather tomorrow")["status"] == "refused"


# ---------- plug-ins ----------
def wait_for(check, seconds=60):
    for _ in range(seconds * 2):
        if check():
            return
        time.sleep(0.5)
    raise AssertionError("it did not happen in time")


def test_drop_in_a_strategy_while_the_system_runs(web):
    """No rebuild, no restart. The same ID must then be gone again when the file is deleted."""
    file = pathlib.Path("plugins/strategies/e2e_drop_in.yaml")
    text = "name: Drop-in test\nidea: x\nrules:\n  - {field: close, op: '>', value: 0}\nrank_by: close\n"

    def works() -> set[int]:
        codes = {web.post("/api/screens", json={"strategy_id": "e2e_drop_in"}).status_code for _ in range(8)}
        time.sleep(1)
        return codes

    try:
        file.write_text(text)
        wait_for(lambda: works() == {200})
        # The calls above may all have reached the same replica, because connections are reused.
        # Give the other one time to load the good version too, or it has nothing to fall back to.
        time.sleep(15)
        file.write_text(text.replace("field: close", "field: nonsense"))
        status = lambda: next(p for p in web.get("/api/system").json()["plugins"] if "e2e" in p["file"])  # noqa: E731
        wait_for(lambda: status()["state"] == "previous version active")
        assert "nonsense" in status()["problems"][0]
        assert works() == {200}  # the last good version still answers
    finally:
        file.unlink()
    wait_for(lambda: works() == {404})


# ---------- idempotency ----------
def test_the_same_key_gives_the_same_answer(web):
    key = {"idempotency-key": f"e2e-{time.time_ns()}"}
    first = web.post("/api/research", json={"question": "golden cross"}, headers=key).json()
    second = web.post("/api/research", json={"question": "golden cross"}, headers=key).json()
    assert first["job_id"] == second["job_id"] and second["repeated"] is True
    assert web.post("/api/research", json={"question": "macd"}, headers=key).status_code == 422


# ---------- roles ----------
def person(name, role):
    password = "a-long-enough-password"
    command = ["docker", "compose", "exec", "-T", "gateway", "python", "-m", "scout.gateway.users"]
    subprocess.run(
        [*command, "add", name, role], input=f"{password}\n{password}\n", text=True, capture_output=True
    )
    c = Patient(base_url=URL, headers=HEADERS, timeout=60)
    assert c.post("/api/login", json={"username": name, "password": password}).status_code == 200
    return c


def test_roles(web):
    viewer, analyst = person("e2e-viewer", "viewer"), person("e2e-analyst", "analyst")
    screen = {"strategy_id": "golden_cross"}
    assert viewer.post("/api/screens", json=screen).status_code == 200
    assert viewer.post("/api/research", json={"question": "golden cross"}).status_code == 403
    assert viewer.post("/api/backtests", json=screen).status_code == 403
    for c in (viewer, analyst):
        assert c.post("/api/advice", json={"scope": "best"}).status_code == 403
        assert c.get("/api/holdings").status_code == c.get("/api/system").status_code == 403
    mine = web.post("/api/research", json={"question": "golden cross"}).json()["job_id"]
    theirs = analyst.post("/api/research", json={"question": "golden cross"}).json()["job_id"]
    assert analyst.get(f"/api/research/{mine}").status_code == 404
    assert web.get(f"/api/research/{theirs}").status_code == 200  # an admin sees all of them


def test_only_the_admin_learns_what_is_held(web):
    question = "Which stocks did not cross the 200 day moving average and all time high?"
    held = {h["symbol"] for h in web.get("/api/holdings").json()}
    assert held
    analyst = person("e2e-analyst", "analyst")
    answer = ask(analyst, question)["result"]
    assert not any(s["already_held"] for s in answer["stocks"])


# ---------- several strategies, allocations and order plans ----------
BLEND = {
    "strategy_id": "momentum_12_1",
    "more": [{"strategy_id": "low_volatility_trend"}, {"strategy_id": "breakout_52w_high"}],
}


def test_several_strategies_together(web):
    anyone = web.post("/api/screens", json=BLEND | {"limit": 200}).json()
    two = web.post("/api/screens", json=BLEND | {"need": 2, "limit": 200}).json()
    fit = [r["metrics"]["fit"] for r in anyone["rows"]]
    assert fit == sorted(fit, reverse=True) and 0 < min(fit) and max(fit) <= 100
    assert {r["symbol"] for r in two["rows"]} == {
        r["symbol"] for r in anyone["rows"] if len(r["matched_by"]) >= 2
    }


def test_a_saved_combination_runs_like_the_original(web):
    body = {
        "name": "Two of three",
        "need": 2,
        "parts": [{"strategy_id": BLEND["strategy_id"]}, *BLEND["more"]],
    }
    saved = web.post("/api/custom-strategies", json=body)
    assert saved.status_code == 201, saved.text
    try:
        a = web.post("/api/screens", json={"strategy_id": saved.json()["id"]}).json()
        b = web.post("/api/screens", json=BLEND | {"need": 2}).json()
        assert [r["symbol"] for r in a["rows"]] == [r["symbol"] for r in b["rows"]]
    finally:
        assert web.delete(f"/api/custom-strategies/{saved.json()['id']}").status_code == 200


@pytest.fixture
def plan(web):
    rows = web.post("/api/screens", json=BLEND).json()["rows"][:3]
    picks = [{"symbol": r["symbol"], "fit": r["metrics"]["fit"]} for r in rows]
    a = web.post(
        "/api/allocations", json={"picks": picks, "amount": 40_000, "method": "fit", "max_share_pct": 50}
    ).json()
    assert 0 < a.get("total", 0) <= 40_000, a
    body = {
        "lines": [{"symbol": x["symbol"], "quantity": x["quantity"]} for x in a["lines"] if x["quantity"]]
    }
    return body, {"idempotency-key": os.urandom(8).hex()}


def test_an_order_plan_is_made_once_and_can_be_cancelled(web, plan):
    body, key = plan
    first, second = (web.post("/api/order-plans", json=body, headers=key).json() for _ in range(2))
    assert first["id"] == second["id"] and first["status"] == "waiting"
    assert web.post("/api/order-plans", json=body).status_code == 422, "a plan without a key was accepted"
    assert web.post(f"/api/order-plans/{first['id']}/cancel").status_code == 200
    assert (
        next(p for p in web.get("/api/order-plans").json() if p["id"] == first["id"])["status"] == "cancelled"
    )


def ingest(method, path, body):
    key = next(x.split("=", 1)[1] for x in open(".env").read().splitlines() if x.startswith("INGEST_KEY="))
    r = httpx.request(
        method, f"{URL}/api/ingest{path}", headers={"authorization": f"Bearer {key}"}, json=body, timeout=30
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_sales_and_stop_losses_only_for_what_is_held(web):
    held = {h["symbol"]: h["quantity"] for h in web.get("/api/holdings").json()}
    symbol, quantity = next(iter(held.items()))

    def plan(kind, n, **line):
        body = {"kind": kind, "lines": [{"symbol": symbol, "quantity": n} | line]}
        return web.post("/api/order-plans", json=body, headers={"idempotency-key": os.urandom(8).hex()})

    assert plan("sell", int(quantity) + 1).status_code == 422
    for kind, line in (("sell", {}), ("stop", {"stop_pct": 10})):
        p = plan(kind, 1, **line)
        assert p.status_code == 201 and p.json()["kind"] == kind, p.text
        assert web.post(f"/api/order-plans/{p.json()['id']}/cancel").status_code == 200


def test_live_prices_accounts_and_news_reach_a_suggestion(web):
    subprocess.run(["scripts/live.sh", "--demo"], check=True)
    assert len(web.get("/api/quotes").json()) == 60
    ingest(
        "PUT",
        "/accounts",
        [{"symbol": "DEMO05", "source": "e2e", "data": {"acc_roce_pct": 40, "acc_pe": 11}}],
    )
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ingest(
        "PUT",
        "/news",
        [
            {
                "symbol": "DEMO05",
                "title": "Auditor resigns",
                "url": "https://example.com/e2e",
                "source": "e2e",
                "published": now,
            }
        ],
    )
    time.sleep(11)  # each screener looks for new figures every ten seconds
    (row,) = web.post("/api/advice", json={"symbols": ["DEMO05"]}).json()["rows"]
    assert row["live"] and row["accounts"] and "It earns more than 15% on the capital it uses" in row["for"]
    assert row["suggestion"] != "Consider buying" and "Auditor resigns" in row["against"][-1]
    rule = {"field": "acc_pe", "op": "<", "value": 12}
    screen = {
        "strategy_id": "momentum_12_1",
        "params": {"top_percent": 100, "min_momentum_pct": -100},
        "extra_rules": [rule],
    }
    assert [r["symbol"] for r in web.post("/api/screens", json=screen).json()["rows"]] == ["DEMO05"]
    assert web.post("/api/backtests", json=screen).status_code == 422
    assert web.post("/api/advice/backtest").json()["months"] > 24


def test_a_suggestion_is_explained_only_to_the_admin(web):
    symbol = web.get("/api/holdings").json()[0]["symbol"]
    before = web.post("/api/advice", json={"symbols": [symbol]}).json()["rows"][0]
    r = web.post("/api/advice/explain", json={"symbol": symbol})
    assert r.status_code == 202
    for _ in range(120):
        job = web.get(f"/api/research/{r.json()['job_id']}").json()
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.5)
    assert job["status"] == "done" and job["result"]["suggestion"] == before["suggestion"]
    assert (
        job["result"]["text"] or job["result"]["fallbacks"]
    )  # without a model, it says why there is no text
    analyst = person("e2e-analyst", "analyst")
    assert analyst.post("/api/advice/explain", json={"symbol": symbol}).status_code == 403


def test_the_way_to_claude_is_closed_without_its_key(web):
    empty = {"output": None}
    for key in ("wrong", "x" * 64):
        headers = {"authorization": f"Bearer {key}"}
        assert httpx.post(URL + "/api/claude/next", headers=headers).status_code == 401
    assert web.post("/api/claude/next").status_code == 401  # nor does a signed-in browser open it
    assert web.post(f"/api/claude/replies/{'0' * 8}-0000-0000-0000-{'0' * 12}", json=empty).status_code == 401


def test_the_browser_session_cannot_act_as_the_order_desk(web):
    for c in (web, httpx.Client(base_url=URL, headers=HEADERS)):
        assert c.get("/api/desk/plans").status_code == 401
