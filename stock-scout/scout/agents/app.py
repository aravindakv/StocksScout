"""Agents API: accepts questions, puts them on the queue, returns results. The worker does the work."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

from scout.agents import bridge, queue, store
from scout.agents.config import settings
from scout.agents.guardrails import check_question
from scout.agents.llm import Llm
from scout.common.contracts import ClaudeReply, ResearchJob
from scout.common.db import make_pool, ping
from scout.common.service import create_app, require_internal

pool = make_pool(settings.database_url)
redis = Redis.from_url(settings.redis_url, decode_responses=True)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await pool.open()
    yield
    await redis.aclose()
    await pool.close()


async def ready() -> None:
    await ping(pool)
    await redis.ping()


app = create_app("agents", lifespan=lifespan, ready=ready, log_level=settings.log_level)
api = APIRouter(prefix="/v1", dependencies=[Depends(require_internal(settings.internal_token))])


@api.post("/research", status_code=202)
async def ask(job: ResearchJob) -> dict[str, Any]:
    # Checked here as well as in the graph, so that a pasted password never reaches the database.
    if job.symbol is None and (reason := check_question(job.question)):
        raise HTTPException(422, reason)
    try:
        job_id, status = await store.create(pool, str(uuid.uuid4()), job)
    except store.KeyReused:
        raise HTTPException(422, "this idempotency key was used for another question") from None
    if status in ("new", "queued"):
        # 'queued' happens when an earlier attempt stored the job but could not reach the queue.
        # A second entry in the queue does no harm, because only one worker can claim the job.
        try:
            await queue.ensure_group(redis)
            await queue.push(redis, job_id)
        except queue.QueueFull:
            await store.remove(pool, job_id)  # so that the same key can be used again later
            detail = "Too many questions are waiting. Try again shortly."
            raise HTTPException(503, detail, {"Retry-After": "30"}) from None
        except RedisError:
            raise HTTPException(
                503, "The queue is unavailable. Try again shortly.", {"Retry-After": "10"}
            ) from None
    return {"job_id": job_id, "repeated": status != "new"}


@api.get("/research/{job_id}")
async def result(job_id: uuid.UUID, owner: str | None = None) -> dict[str, Any]:
    job = await store.read(pool, str(job_id), owner)
    if job is None:  # the same answer whether it does not exist or belongs to someone else
        raise HTTPException(404, "no such job")
    return job


@api.get("/llm-summary")
async def llm_summary(days: int = 7) -> dict[str, Any]:
    llm = Llm(redis)
    return await store.llm_summary(pool, days) | {
        "provider": settings.llm_provider,
        "claude_connected": await bridge.connected(redis),
        "claude_calls_today": await llm.plan_calls_today(),
        "claude_calls_per_day": settings.claude_calls_per_day,
        "spent_today_usd": float(await llm.spent_today()),
    }


# ---------- for scripts/claude.sh, outside Docker ----------
@api.post("/claude/next")
async def next_question() -> dict[str, Any]:
    return {"question": await bridge.next_question(redis)}


@api.post("/claude/replies/{question_id}")
async def bring_reply(question_id: uuid.UUID, reply: ClaudeReply) -> dict[str, bool]:
    return {"accepted": await bridge.bring_back(redis, str(question_id), reply)}


app.include_router(api)
