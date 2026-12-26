"""Takes research jobs from the queue and runs them through the agent graph.

  python -m scout.agents.worker

Start as many copies as you like: the queue gives each job to one of them.
"""

import asyncio
import signal
import socket
import time
from typing import Any

import structlog
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from redis.asyncio import Redis
from redis.exceptions import RedisError

from scout.agents import headlines, queue, store
from scout.agents.config import settings
from scout.agents.explain import explain
from scout.agents.graph import Agents, build
from scout.agents.llm import Call, Llm
from scout.agents.messages import Message
from scout.common.db import Pool, make_pool
from scout.common.resilience import CircuitOpenError, ResilientClient, UpstreamError
from scout.common.service import configure_logging

log = structlog.get_logger()
JOBS = Counter("research_jobs_total", "Finished jobs", ["status"])
SECONDS = Histogram("research_job_seconds", "Job duration", buckets=(1, 2, 5, 10, 20, 40, 60, 120, 240))
DEPTH = Gauge("research_queue_depth", "Jobs waiting or running")
SPEND = Gauge("llm_spend_today_usd", "Reserved and spent on the language model today (UTC)")
JOB_TIMEOUT = 240  # below CLAIM_AFTER_MS, so a live job is never taken over


async def run_job(
    graph: Any, llm: Llm, screener: ResilientClient, pool: Pool, job_id: str, *, takeover: bool
) -> str:
    job = await store.start(pool, job_id, takeover=takeover)
    if job is None:
        return "skipped"
    answer: dict[str, Any] = {}
    seq = 0
    if symbol := job.pop("symbol"):

        async def emit(new: list[Message]) -> None:
            nonlocal seq
            await store.add_messages(pool, job_id, seq, new)
            seq += len(new)

        answer = await explain(llm, screener, symbol, is_owner=job["is_owner"], emit=emit)
        await store.finish(pool, job_id, answer["status"], answer)
        return answer["status"]
    # Messages are saved as they are produced, so the web page can show the progress.
    async for step in graph.astream(job, stream_mode="updates"):
        for update in step.values():
            if new := update.get("messages"):
                await store.add_messages(pool, job_id, seq, new)
                seq += len(new)
            answer = update.get("answer", answer)
    await store.finish(pool, job_id, answer["status"], answer)
    return answer["status"]


async def main() -> None:
    configure_logging("worker", settings.log_level)
    start_http_server(9100)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    # The client must wait longer than the blocking read in queue.take, which lasts 5 seconds.
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=15)
    screener = ResilientClient("screener", settings.screener_url, settings.internal_token, timeout=30)
    market = ResilientClient("marketdata", settings.marketdata_url, settings.internal_token)
    name, current_job, last_cleanup = socket.gethostname(), "", float("-inf")

    async with make_pool(settings.database_url, max_size=3) as pool:

        async def record(call: Call) -> None:
            await store.record_call(pool, current_job or None, call)

        llm = Llm(redis, record)
        graph = build(Agents(llm, screener, market))
        await queue.ensure_group(redis)
        log.info("worker_ready", worker=name, llm=settings.llm_provider)
        while not stop.is_set():  # on SIGTERM the current job is finished first
            try:
                DEPTH.set(await queue.depth(redis))
                SPEND.set(float(await llm.spent_today()))
                job = await queue.take(redis, name)
            except RedisError as exc:
                log.error("queue_unavailable", error=type(exc).__name__)
                await asyncio.sleep(3)
                continue
            if job is None:  # nothing to do: a good moment for the headlines, and to clean up once a day
                current_job = ""
                structlog.contextvars.clear_contextvars()
                try:
                    await headlines.read_some(llm, market, redis)
                except Exception:  # reading ahead is a convenience and must never stop the worker
                    log.exception("headlines_crashed")
                if time.monotonic() - last_cleanup > 86_400:
                    last_cleanup = time.monotonic()
                    log.info("old_jobs_deleted", count=await store.forget(pool, settings.keep_jobs_days))
                continue
            entry_id, job_id, deliveries = job
            current_job = job_id
            structlog.contextvars.bind_contextvars(request_id=job_id)
            try:
                if deliveries > queue.MAX_DELIVERIES:
                    await store.finish(pool, job_id, "failed", {"reason": "The job failed repeatedly."})
                    await queue.bury(redis, entry_id, job_id)
                    JOBS.labels("dead").inc()
                    continue
                with SECONDS.time():
                    async with asyncio.timeout(JOB_TIMEOUT):
                        status = await run_job(graph, llm, screener, pool, job_id, takeover=deliveries > 1)
            except (CircuitOpenError, UpstreamError, TimeoutError) as exc:
                log.warning("job_failed", error=str(exc) or "timeout")
                status = "failed"
                await store.finish(
                    pool, job_id, status, {"reason": "A service was unavailable. Please try again."}
                )
            except Exception:
                log.exception("job_crashed")
                status = "failed"
                await store.finish(
                    pool, job_id, status, {"reason": "Something went wrong. The log has details."}
                )
            await queue.done(redis, entry_id)
            JOBS.labels(status).inc()
            log.info("job_finished", status=status)
    await screener.aclose()
    await market.aclose()
    await redis.aclose()


if __name__ == "__main__":
    asyncio.run(main())
