"""Job queue on a Redis stream. A job is removed only after a worker finished it, so a worker that
crashes does not lose it: another one claims the job after CLAIM_AFTER_MS."""

from redis.asyncio import Redis
from redis.exceptions import ResponseError

STREAM, GROUP, DEAD = "jobs:research", "workers", "jobs:research:dead"
CLAIM_AFTER_MS = 300_000  # longer than the slowest job
MAX_DELIVERIES = 3
MAX_WAITING = 100


class QueueFull(Exception):
    pass


async def ensure_group(r: Redis) -> None:
    try:
        await r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def depth(r: Redis) -> int:
    """Jobs waiting or running. Finished jobs are deleted, so this is the length of the stream."""
    return int(await r.xlen(STREAM))


async def push(r: Redis, job_id: str) -> None:
    if await depth(r) >= MAX_WAITING:
        raise QueueFull
    await r.xadd(STREAM, {"job_id": job_id})


async def take(r: Redis, worker: str, block_ms: int = 5000) -> tuple[str, str, int] | None:
    """Returns (entry id, job id, delivery count), preferring jobs that another worker abandoned."""
    claimed = await r.xautoclaim(STREAM, GROUP, worker, min_idle_time=CLAIM_AFTER_MS, start_id="0-0", count=1)
    entries = claimed[1]
    if not entries:
        reply = await r.xreadgroup(GROUP, worker, {STREAM: ">"}, count=1, block=block_ms)
        if not reply:
            return None
        entries = next(iter(reply.values()))[0] if isinstance(reply, dict) else reply[0][1]
    entry_id, fields = entries[0]
    pending = await r.xpending_range(STREAM, GROUP, min=entry_id, max=entry_id, count=1)
    deliveries = int(pending[0]["times_delivered"]) if pending else 1
    return entry_id, fields["job_id"], deliveries


async def done(r: Redis, entry_id: str) -> None:
    async with r.pipeline(transaction=True) as p:
        p.xack(STREAM, GROUP, entry_id)
        p.xdel(STREAM, entry_id)
        await p.execute()


async def bury(r: Redis, entry_id: str, job_id: str) -> None:
    await r.xadd(DEAD, {"job_id": job_id}, maxlen=1000)
    await done(r, entry_id)
