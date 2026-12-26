"""Jobs, the agents' message log, and the record of model calls."""

import json
from typing import Any

from scout.agents.llm import Call
from scout.agents.messages import Message
from scout.common.contracts import ResearchJob
from scout.common.db import Pool


class KeyReused(Exception):
    """An idempotency key came back with a different question."""


async def create(pool: Pool, job_id: str, job: ResearchJob) -> tuple[str, str]:
    """Stores the job and returns (id, status). If this person sent the same key before, nothing new
    is stored and the first job is returned. The unique index decides, so two copies of a request
    that arrive at the same moment cannot both win."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """insert into jobs (id, question, status, owner, may_see_holdings, is_owner, symbol, idempotency_key)
               values (%s, %s, 'queued', %s, %s, %s, %s, %s)
               on conflict (owner, idempotency_key) do nothing returning id""",
            (
                job_id,
                job.question,
                job.owner,
                job.may_see_holdings,
                job.is_owner,
                job.symbol,
                job.idempotency_key,
            ),
        )
        if await cur.fetchone():
            return job_id, "new"
        cur = await conn.execute(
            "select id, question, status from jobs where owner = %s and idempotency_key = %s",
            (job.owner, job.idempotency_key),
        )
        first = await cur.fetchone()
    assert first
    if first["question"] != job.question:
        raise KeyReused
    return str(first["id"]), first["status"]


async def remove(pool: Pool, job_id: str) -> None:
    async with pool.connection() as conn:
        await conn.execute("delete from jobs where id = %s", (job_id,))


async def start(pool: Pool, job_id: str, *, takeover: bool) -> dict[str, Any] | None:
    """Claims a job. Returns None if there is nothing to do, because the same job can be in the queue
    twice. A job that is running already is taken over only if the queue says its worker is gone."""
    states = ["queued", "running"] if takeover else ["queued"]
    async with pool.connection() as conn:
        cur = await conn.execute(
            """update jobs set status = 'running' where id = %s and status = any(%s)
               returning question, may_see_holdings, is_owner, symbol""",
            (job_id, states),
        )
        row = await cur.fetchone()
        if row:  # what an earlier attempt left behind
            await conn.execute("delete from messages where job_id = %s", (job_id,))
        return row


async def add_messages(pool: Pool, job_id: str, first: int, items: list[Message]) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into messages (job_id, seq, sender, recipient, kind, payload)
               values (%s, %s, %s, %s, %s, %s) on conflict do nothing""",
            [
                (job_id, first + i, m.sender, m.recipient, m.kind, json.dumps(m.payload))
                for i, m in enumerate(items)
            ],
        )


async def finish(pool: Pool, job_id: str, status: str, result: dict[str, Any]) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "update jobs set status = %s, result = %s, finished_at = now() where id = %s",
            (status, json.dumps(result), job_id),
        )


async def read(pool: Pool, job_id: str, owner: str | None) -> dict[str, Any] | None:
    """`owner` limits the search to the jobs of one person."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select id, question, status, result, created_at, finished_at from jobs
               where id = %s and (%s::text is null or owner = %s)""",
            (job_id, owner, owner),
        )
        job = await cur.fetchone()
        if job is None:
            return None
        cur = await conn.execute(
            """select seq, sender, recipient, kind, created_at from messages
               where job_id = %s order by seq""",
            (job_id,),
        )
        return job | {"messages": await cur.fetchall()}


async def record_call(pool: Pool, job_id: str | None, c: Call) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            """insert into llm_calls (job_id, agent, model, prompt_version, outcome, input_tokens,
                                      output_tokens, cost_usd, latency_ms)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (job_id, c.agent, c.model, c.prompt_version, c.outcome, c.input_tokens, c.output_tokens,
             c.cost_usd, c.latency_ms),
        )  # fmt: skip


async def llm_summary(pool: Pool, days: int) -> dict[str, Any]:
    """What an admin needs to judge the language model: volume, cost, speed, reliability, honesty."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select agent, model, prompt_version, count(*) as calls,
                      count(*) filter (where outcome = 'remembered') as remembered,
                      count(*) filter (where outcome not in ('ok', 'remembered', 'not needed')) as failed,
                      sum(input_tokens) as input_tokens, sum(output_tokens) as output_tokens,
                      sum(cost_usd)::float as cost_usd,
                      coalesce(percentile_cont(0.95) within group (order by latency_ms)
                        filter (where outcome = 'ok'), 0) as p95_ms
               from llm_calls where created_at > now() - make_interval(days => %s)
               group by agent, model, prompt_version order by max(created_at) desc""",
            (days,),
        )
        calls = await cur.fetchall()
        cur = await conn.execute(
            """with recent as (select * from jobs where created_at > now() - make_interval(days => %s))
               select count(*) as questions,
                      count(*) filter (where status = 'done') as answered,
                      count(*) filter (where status = 'refused') as refused,
                      count(*) filter (where status = 'failed') as failed,
                      count(*) filter (where jsonb_array_length(coalesce(result->'fallbacks','[]')) > 0)
                        as answered_with_fallback,
                      count(*) filter (where exists (select 1 from messages m where m.job_id = recent.id
                        and m.kind = 'review' and m.payload->>'approved' = 'false'))
                        as text_rejected_by_critic,
                      percentile_cont(0.95) within group
                        (order by extract(epoch from finished_at - created_at)) as p95_seconds
               from recent""",
            (days,),
        )
        answers = await cur.fetchone()
    return {"days": days, "calls": calls, "answers": answers}


async def forget(pool: Pool, days: int) -> int:
    """Deletes old jobs; their messages and call records go with them."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "delete from jobs where created_at < now() - make_interval(days => %s)", (days,)
        )
        await conn.execute(  # reading headlines belongs to no job
            "delete from llm_calls where created_at < now() - make_interval(days => %s)", (days,)
        )
        return cur.rowcount
