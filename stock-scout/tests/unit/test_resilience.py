import asyncio

import httpx
import pytest
import respx

from scout.common import resilience
from scout.common.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    RateLimiter,
    ResilientClient,
    UpstreamError,
)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def fail(b):
    with pytest.raises(ValueError), b.guard():
        raise ValueError


def test_breaker_opens_probes_and_closes():
    clock = Clock()
    b = CircuitBreaker("t", failure_threshold=3, reset_seconds=30, clock=clock)
    for _ in range(3):
        fail(b)
    assert b.state == "open"
    with pytest.raises(CircuitOpenError):
        b.before_call()
    clock.now = 31
    b.before_call()  # the one probe
    with pytest.raises(CircuitOpenError):
        b.before_call()  # everyone else waits for its outcome
    b.success()
    assert b.state == "closed"


def test_failed_probe_opens_again_and_success_resets_the_count():
    clock = Clock()
    b = CircuitBreaker("t2", failure_threshold=2, reset_seconds=10, clock=clock)
    fail(b)
    with b.guard():
        pass
    fail(b)
    assert b.state == "closed"  # the two failures were not consecutive
    fail(b)
    clock.now = 11
    fail(b)
    assert b.state == "open"


async def test_cancelled_probe_does_not_block_the_breaker():
    clock = Clock()
    b = CircuitBreaker("t3", failure_threshold=1, reset_seconds=1, clock=clock)
    fail(b)
    clock.now = 2
    with pytest.raises(asyncio.CancelledError), b.guard():
        raise asyncio.CancelledError
    b.before_call()


def test_rate_limiter_spacing():
    clock, slept = Clock(), []

    def sleep(s):
        slept.append(s)
        clock.now += s

    limiter = RateLimiter(2, clock, sleep)
    for _ in range(4):
        limiter.wait()
    assert slept == [0.5, 0.5, 0.5]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(resilience, "backoff", lambda *_: 0)
    return ResilientClient(
        "up", "http://up", "token", retries=2, breaker=CircuitBreaker("up", failure_threshold=3)
    )


@respx.mock
async def test_get_is_retried_until_it_works(client):
    route = respx.get("http://up/x").mock(
        side_effect=[httpx.ConnectError("no"), httpx.Response(503), httpx.Response(200, json=1)]
    )
    assert await client.request("GET", "/x") == 1
    assert route.call_count == 3


@respx.mock
async def test_post_is_not_repeated(client):
    route = respx.post("http://up/x").mock(return_value=httpx.Response(503))
    with pytest.raises(UpstreamError):
        await client.request("POST", "/x")
    assert route.call_count == 1


@respx.mock
async def test_open_circuit_stops_calls_and_4xx_does_not_open_it(client):
    route = respx.get("http://up/x").mock(return_value=httpx.Response(404, json={"detail": "nope"}))
    for _ in range(10):
        with pytest.raises(UpstreamError):
            await client.request("GET", "/x")
    assert client.breaker.state == "closed" and route.call_count == 10
    route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises((UpstreamError, CircuitOpenError)):
        await client.request("GET", "/x")
    before = route.call_count
    with pytest.raises(CircuitOpenError):
        await client.request("GET", "/x")
    assert route.call_count == before
