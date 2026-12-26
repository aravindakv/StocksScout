"""What every service gets from the app factory."""

import httpx
import pytest
from fastapi import Depends

from scout.common.resilience import CircuitOpenError, UpstreamError
from scout.common.service import create_app, require_internal

TOKEN = "a-token-that-only-this-test-knows"


def client(ready=None):
    app = create_app("probe", ready=ready)

    @app.get("/v1/secret", dependencies=[Depends(require_internal(TOKEN))])
    async def secret():
        return "inside"

    @app.get("/v1/fails/{how}")
    async def fails(how: str):
        raise {
            "open": CircuitOpenError("neighbour", 7),
            "theirs": UpstreamError("neighbour", 500, "down"),
            "ours": UpstreamError("neighbour", 404, "no such thing"),
        }[how]

    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://probe")


async def test_alive_is_not_the_same_as_ready():
    async def database_down():
        raise OSError

    async with client(database_down) as c:
        assert (await c.get("/healthz")).status_code == 200
        assert (await c.get("/readyz")).status_code == 503
    async with client() as c:
        assert (await c.get("/readyz")).json() == {"status": "ready"}


async def test_internal_routes_need_the_token():
    async with client() as c:
        assert (await c.get("/v1/secret")).status_code == 401
        assert (await c.get("/v1/secret", headers={"x-internal-token": "wrong"})).status_code == 401
        assert (await c.get("/v1/secret", headers={"x-internal-token": TOKEN})).json() == "inside"


@pytest.mark.parametrize(("how", "status"), [("open", 503), ("theirs", 502), ("ours", 404)])
async def test_a_failing_neighbour_gives_a_clear_answer(how, status):
    async with client() as c:
        r = await c.get(f"/v1/fails/{how}")
    assert r.status_code == status and r.json()["detail"]
    assert ("retry-after" in r.headers) == (how == "open")


async def test_request_id_and_metrics():
    async with client() as c:
        assert (await c.get("/healthz", headers={"x-request-id": "abc"})).headers["x-request-id"] == "abc"
        text = (await c.get("/metrics")).text
        assert 'http_requests_total{method="GET",route="/healthz",service="probe",status="200"}' in text
        assert (await c.get("/docs")).status_code == 404
