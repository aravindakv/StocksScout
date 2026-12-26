"""Questions, messages and model calls against a real Postgres."""

import asyncio
import uuid
from decimal import Decimal

import pytest

from scout.agents import store
from scout.agents.llm import Call
from scout.agents.messages import Message
from scout.common.contracts import ResearchJob
from scout.common.db import make_pool

pytestmark = pytest.mark.integration


def job(question="golden cross", owner="ravi", key="key-12345", holdings=False):
    return ResearchJob(question=question, owner=owner, may_see_holdings=holdings, idempotency_key=key)


def new() -> str:
    return str(uuid.uuid4())


@pytest.fixture
async def agents(url):
    async with make_pool(url("agents")) as p:
        async with p.connection() as c:
            await c.execute("truncate jobs cascade")
        yield p


async def test_twenty_copies_of_one_request_make_one_job(agents):
    results = await asyncio.gather(*(store.create(agents, new(), job()) for _ in range(20)))
    assert len({id for id, _ in results}) == 1
    assert (
        sorted(s for _, s in results) == ["new"] + ["queued"] * 19
        or [s for _, s in results].count("new") == 1
    )


async def test_keys_belong_to_a_person_and_to_a_question(agents):
    first, _ = await store.create(agents, new(), job())
    other, status = await store.create(agents, new(), job(owner="meena"))
    assert other != first and status == "new"
    with pytest.raises(store.KeyReused):
        await store.create(agents, new(), job(question="something else"))
    a, _ = await store.create(agents, new(), job(key=None))
    b, _ = await store.create(agents, new(), job(key=None))
    assert a != b  # without a key, every request is new


async def test_only_one_worker_can_claim_a_job(agents):
    id, _ = await store.create(agents, new(), job())
    claims = await asyncio.gather(*(store.start(agents, id, takeover=False) for _ in range(5)))
    assert sum(c is not None for c in claims) == 1
    assert await store.start(agents, id, takeover=True)  # its worker died
    await store.finish(agents, id, "done", {"fallbacks": []})
    assert await store.start(agents, id, takeover=True) is None  # finished work is not repeated


async def test_a_job_knows_what_to_do_and_for_whom(agents):
    explain = ResearchJob(
        question="Explain", owner="ravi", may_see_holdings=True, is_owner=True, symbol="INFY"
    )
    id, _ = await store.create(agents, new(), explain)
    assert await store.start(agents, id, takeover=False) == {
        "question": "Explain", "may_see_holdings": True, "is_owner": True, "symbol": "INFY",
    }  # fmt: skip
    id, _ = await store.create(agents, new(), job())
    started = await store.start(agents, id, takeover=False)
    assert (started["is_owner"], started["symbol"]) == (False, None)


async def test_answers_are_private_to_their_owner(agents):
    id, _ = await store.create(agents, new(), job())
    assert await store.read(agents, id, "ravi")
    assert await store.read(agents, id, "meena") is None
    assert await store.read(agents, id, None)  # admin


async def test_calls_from_memory_and_without_a_job_are_counted(agents):
    async with agents.connection() as c:
        await c.execute("delete from llm_calls")
    for outcome in ("ok", "remembered", "circuit open"):
        await store.record_call(agents, None, Call("headlines", "m", "v1", outcome, 0, 0, Decimal(0), 10))
    (row,) = (await store.llm_summary(agents, 7))["calls"]
    assert (row["calls"], row["remembered"], row["failed"]) == (3, 1, 1)


async def test_summary_and_retention(agents):
    id, _ = await store.create(agents, new(), job())
    review = Message(sender="critic", recipient="analyst", kind="review", payload={"approved": False})
    await store.add_messages(agents, id, 0, [review])
    for outcome, cost in (("ok", "0.0085"), ("APITimeoutError", "0.03")):
        await store.record_call(
            agents, id, Call("analyst", "m", "v", outcome, 1000, 1500, Decimal(cost), 1200)
        )
    await store.finish(agents, id, "done", {"fallbacks": ["analyst: x"]})
    s = await store.llm_summary(agents, 7)
    (c,) = s["calls"]
    assert (c["calls"], c["failed"], c["input_tokens"]) == (2, 1, 2000) and c["cost_usd"] == pytest.approx(
        0.0385
    )
    a = s["answers"]
    assert (a["questions"], a["answered"], a["answered_with_fallback"], a["text_rejected_by_critic"]) == (
        1,
        1,
        1,
        1,
    )

    assert await store.forget(agents, 90) == 0
    async with agents.connection() as conn:
        await conn.execute("update jobs set created_at = now() - interval '91 days'")
    assert await store.forget(agents, 90) == 1
    async with agents.connection() as conn:
        left = await (
            await conn.execute(
                "select (select count(*) from messages) + (select count(*) from llm_calls) as n"
            )
        ).fetchone()
    assert left["n"] == 0  # everything that belonged to the job went with it
