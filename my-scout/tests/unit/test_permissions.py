import os

import pytest

os.environ |= {
    "SCOUT_PASSWORD_HASH": "x",
    "SESSION_SECRET": "s" * 40,
    "INGEST_KEY": "k" * 30,
    "DATABASE_URL": "postgresql://unused",
    "DESK_KEY": "d" * 30,
    "BRIDGE_KEY": "b" * 30,
}

from scout.gateway.app import P, api, app, bridge, desk, ingest  # noqa: E402
from scout.gateway.permissions import ROLES  # noqa: E402

# The whole policy in one place. A change to the permissions must change this table as well.
EXPECTED = {
    "GET /api/me": None,  # any signed-in person
    "GET /api/strategies": P.SCREENS_RUN,
    "GET /api/fields": P.SCREENS_RUN,
    "POST /api/screens": P.SCREENS_RUN,
    "POST /api/custom-strategies": P.STRATEGIES_WRITE,
    "DELETE /api/custom-strategies/{strategy_id}": P.STRATEGIES_WRITE,
    "POST /api/backtests": P.BACKTESTS_RUN,
    "POST /api/backtests/stocks": P.BACKTESTS_RUN,
    "POST /api/research": P.RESEARCH_ASK,
    "GET /api/research/{job_id}": P.RESEARCH_ASK,
    "GET /api/holdings": P.HOLDINGS_READ,
    "GET /api/system": P.SYSTEM_READ,
    "GET /api/quotes": P.SCREENS_RUN,
    "GET /api/chart/{symbol}": P.SCREENS_RUN,
    "GET /api/classes": P.SCREENS_RUN,
    "GET /api/loader": P.SCREENS_RUN,
    "POST /api/tax": P.ORDERS_PLAN,
    "POST /api/advice": P.ADVICE_READ,
    "POST /api/advice/explain": P.ADVICE_READ,
    "POST /api/advice/backtest": P.ADVICE_READ,
    "POST /api/advice/backtest/stocks": P.ADVICE_READ,
    "POST /api/allocations": P.ORDERS_PLAN,
    "POST /api/order-plans": P.ORDERS_PLAN,
    "GET /api/order-plans": P.ORDERS_PLAN,
    "POST /api/order-plans/{plan_id}/cancel": P.ORDERS_PLAN,
}


def test_every_route_names_the_expected_permission():
    found = {}
    for r in api.routes:
        needed = [d.dependency.permission for d in r.dependencies if hasattr(d.dependency, "permission")]
        assert len(needed) <= 1
        found[f"{next(iter(r.methods))} {r.path}"] = needed[0] if needed else None
    assert found == EXPECTED


def test_nothing_else_is_reachable():
    known = {r.path for r in api.routes} | {r.path for r in ingest.routes} | {r.path for r in desk.routes}
    known |= {r.path for r in bridge.routes}
    known |= {"/", "/static/{name}", "/api/login", "/api/logout", "/healthz", "/readyz", "/metrics"}
    assert {path for path in _paths(app.routes)} <= known


def _paths(routes):
    for r in routes:
        inner = getattr(r, "routes", None) or getattr(getattr(r, "original_router", None), "routes", None)
        if inner:
            yield from _paths(inner)
        else:
            yield r.path


@pytest.mark.parametrize(
    ("role", "forbidden"),
    [
        (
            "viewer",
            {
                P.RESEARCH_ASK,
                P.ORDERS_PLAN,
                P.ADVICE_READ,
                P.HOLDINGS_READ,
                P.SYSTEM_READ,
                P.STRATEGIES_WRITE,
                P.BACKTESTS_RUN,
            },
        ),
        ("analyst", {P.ORDERS_PLAN, P.ADVICE_READ, P.HOLDINGS_READ, P.SYSTEM_READ, P.RESEARCH_READ_ALL}),
        ("admin", set()),
    ],
)
def test_roles(role, forbidden):
    assert set(P) - ROLES[role] == forbidden | ({P.RESEARCH_READ_ALL} if role == "viewer" else set())
