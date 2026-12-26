import pytest
from fakeredis import FakeAsyncRedis

from scout.agents import queue


@pytest.fixture
async def r():
    redis = FakeAsyncRedis(decode_responses=True)
    await queue.ensure_group(redis)
    await queue.ensure_group(redis)  # a second worker starting must not fail
    return redis


async def test_each_job_goes_to_one_worker_and_disappears_when_done(r):
    await queue.push(r, "a")
    entry, job, deliveries = await queue.take(r, "w1", block_ms=1)
    assert (job, deliveries) == ("a", 1)
    assert await queue.take(r, "w2", block_ms=1) is None
    assert await queue.depth(r) == 1  # still counted while it runs
    await queue.done(r, entry)
    assert await queue.depth(r) == 0


async def test_job_of_a_crashed_worker_is_taken_over(r, monkeypatch):
    await queue.push(r, "a")
    await queue.take(r, "crashed", block_ms=1)
    monkeypatch.setattr(queue, "CLAIM_AFTER_MS", 0)
    entry, job, deliveries = await queue.take(r, "w2", block_ms=1)
    assert (job, deliveries) == ("a", 2)
    await queue.bury(r, entry, job)
    assert await queue.depth(r) == 0 and await r.xlen(queue.DEAD) == 1


async def test_queue_has_a_limit(r, monkeypatch):
    monkeypatch.setattr(queue, "MAX_WAITING", 1)
    await queue.push(r, "a")
    with pytest.raises(queue.QueueFull):
        await queue.push(r, "b")
