# Step 9: Queue, agents API, worker, and the program that asks Claude

**Goal:** questions wait in a queue, and workers answer them. No question is lost or done twice.

**More about it:** `docs/08-agents.md`, sections 6 and 7; `docs/18-language-model.md`

## Create

**`scout/agents/queue.py`**

```python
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
```


**`scout/agents/store.py`**

```python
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
```


**`scout/agents/app.py`**

```python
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
```


**`scout/agents/worker.py`**

```python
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
```


The program that runs outside Docker and asks Claude with your subscription:

**`scout/claude/plan.py`**

```python
"""Asks Claude through Claude Code's own command, `claude -p`, signed in with your subscription.

Anthropic allows this for your own use. It does not allow an app to answer other people through your
subscription, so the system sends only the questions of its owner here (see scout/agents/llm.py).
"""

import asyncio
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from scout.common.contracts import ClaudeQuestion, ClaudeReply

OLDEST = (2, 1, 259)  # the first version that knows every option below
PAUSE_SECONDS = 900  # after a usage limit or a lost login, instead of asking again and again
# Claude Code starts with nothing else from your environment. Above all not with ANTHROPIC_API_KEY,
# which it would prefer to your subscription, and which would bill you for each call.
PASSED_ON = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
    "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "NODE_EXTRA_CA_CERTS",
)  # fmt: skip


class PlanProblem(Exception):
    """Claude Code is missing, too old, or not signed in with a subscription."""


class ClaudePlan:
    def __init__(
        self,
        binary: str = "claude",
        models: tuple[str, ...] = ("claude-haiku-5-5", "claude-sonnet-5-6"),
        calls_per_day: int = 150,
        more_env: dict[str, str] | None = None,
    ) -> None:
        self.binary, self.models, self.calls_per_day = binary, models, calls_per_day
        self.env = {k: os.environ[k] for k in PASSED_ON if k in os.environ} | {
            "CLAUDE_CODE_MAX_RETRIES": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8000",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        self.env |= more_env or {}
        self.paused_until, self.pause_reason = 0.0, ""
        self.day, self.calls = "", 0

    # ---------- before the first question ----------
    async def check(self) -> str:
        """Returns the version, or raises with what you have to do."""
        try:
            _, out, _ = await self._run(["--version"], seconds=20)
        except FileNotFoundError:
            raise PlanProblem("Claude Code is not installed. See guide 18, part 2.") from None
        found = re.match(r"(\d+)\.(\d+)\.(\d+)", out)
        if not found or tuple(map(int, found.groups())) < OLDEST:
            raise PlanProblem(f"Claude Code is too old ({out.strip()}). Update it with: claude update")
        _, out, _ = await self._run(["auth", "status"], seconds=20)
        try:
            method = json.loads(out).get("authMethod")
        except ValueError:
            method = None
        if method == "none":
            raise PlanProblem("Claude Code is not signed in. Sign in with: claude auth login")
        if method not in ("claude.ai", "oauth_token"):
            raise PlanProblem(
                f"Claude Code uses another way to pay than your subscription ({method}). "
                "Sign in with: claude auth login. An API key in ~/.claude/settings.json must go first."
            )
        return found[0]

    # ---------- one question ----------
    async def ask(self, q: ClaudeQuestion) -> ClaudeReply:
        if q.model not in self.models:
            return ClaudeReply(error="model not allowed on this computer")
        if time.time() < self.paused_until:
            return ClaudeReply(error=self.pause_reason)
        if (today := time.strftime("%Y-%m-%d")) != self.day:
            self.day, self.calls = today, 0
        if self.calls >= self.calls_per_day:
            return ClaudeReply(error="daily number of calls reached")
        self.calls += 1
        with tempfile.TemporaryDirectory(prefix="scout-claude-") as empty:  # no project files in reach
            instructions = Path(empty) / "instructions.txt"
            instructions.write_text(q.system, encoding="utf-8")
            try:
                _, out, _ = await self._run(
                    self.command(q, instructions), q.user, seconds=max(1, q.expires - time.time()), cwd=empty
                )
            except TimeoutError:
                return ClaudeReply(error="Claude did not answer in time")
            except OSError:
                return ClaudeReply(error="Claude Code could not be started")
        return self._read(out)

    @staticmethod
    def command(q: ClaudeQuestion, instructions: Path) -> list[str]:
        """Text in, one JSON object out. Without tools, Claude can neither read your files, nor run a
        command, nor open a web page, whatever a headline or a question tells it to do."""
        return [
            "-p", "--model", q.model, "--effort", q.effort,
            "--system-prompt-file", str(instructions),
            "--output-format", "json", "--json-schema", json.dumps(q.json_schema),
            "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",  # no tools of any kind
            "--setting-sources", "", "--disable-slash-commands",  # nothing from your own setup
            "--permission-prompts", "none", "--no-session-persistence",  # nobody answers, nothing is kept
        ]  # fmt: skip

    def _read(self, out: str) -> ClaudeReply:
        try:
            r: dict[str, Any] = json.loads(out)
            used = r.get("usage") or {}
            tokens_in = sum(
                int(used.get(k) or 0)
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            reply = ClaudeReply(input_tokens=tokens_in, output_tokens=int(used.get("output_tokens") or 0))
        except (ValueError, TypeError, AttributeError):
            return ClaudeReply(error="Claude Code gave no readable reply")
        if r.get("is_error"):
            # Only what kind of error: the full text can repeat parts of the question.
            status = r.get("api_error_status")
            if status == 429 or re.search(
                r"(usage|session|weekly|rate) limit|hit your", str(r.get("result")), re.I
            ):
                self._pause("the usage limit of the subscription is reached")
                return ClaudeReply(error=self.pause_reason)
            if status in (401, 403) or r.get("api_error") == "no_credential":
                self._pause("Claude Code is not signed in")
                return ClaudeReply(error=self.pause_reason)
            return reply.model_copy(update={"error": f"Claude reported an error ({status or 'unknown'})"})
        if not isinstance(r.get("structured_output"), dict):
            return reply.model_copy(update={"error": "Claude gave no answer in the agreed form"})
        return reply.model_copy(update={"output": r["structured_output"]})

    def _pause(self, reason: str) -> None:
        self.paused_until, self.pause_reason = time.time() + PAUSE_SECONDS, reason

    async def _run(
        self, arguments: list[str], text: str = "", *, seconds: float, cwd: str | None = None
    ) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            self.binary, *arguments, env=self.env, cwd=cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            async with asyncio.timeout(seconds):
                out, err = await process.communicate(text.encode())
        except BaseException:  # too late, or the program is being stopped: leave nothing running
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        return process.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
```


**`scout/claude/app.py`**

```python
"""Brings the agents' questions to Claude, and the replies back. It runs on your computer, outside
Docker, because your Claude login is there.

  scripts/claude.sh            keep it running while you use the system
  scripts/claude.sh --check    only check Claude Code and the login; no call is made

It opens no port. It asks the gateway for work, so nothing can reach it from outside.
"""

import asyncio
import signal
import sys
import time
from typing import Any

import httpx
from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from scout.claude.plan import ClaudePlan, PlanProblem
from scout.common.contracts import ClaudeQuestion, ClaudeReply

AT_ONCE = 2  # calls side by side


class BridgeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    port: int = 8080  # of the system in Docker
    bridge_key: str = Field(min_length=24)
    claude_bin: str = "claude"
    claude_models: str = "claude-haiku-5-5,claude-sonnet-5-6"  # nothing else may be asked for
    claude_calls_per_day: int = 150


class WrongKey(Exception):
    pass


async def one_round(http: httpx.AsyncClient, plan: Any) -> str | None:
    """Fetches one question and answers it. Returns a line for the terminal, or None if there was none."""
    r = await http.post("/api/claude/next")
    if r.status_code == 401:
        raise WrongKey
    r.raise_for_status()
    if not (body := r.json()["question"]):
        return None
    try:
        q = ClaudeQuestion.model_validate(body)
    except ValidationError:
        return "a question that cannot be read was ignored"
    start = time.monotonic()
    reply: ClaudeReply = await plan.ask(q)
    (await http.post(f"/api/claude/replies/{q.id}", json=reply.model_dump())).raise_for_status()
    result = reply.error or f"{reply.input_tokens} tokens in, {reply.output_tokens} out"
    return f"{q.agent}, {q.model}: {result}, {time.monotonic() - start:.1f} s"  # never the text itself


async def keep_going(http: httpx.AsyncClient, plan: Any) -> None:
    there = True
    while True:
        try:
            line = await one_round(http, plan)
            if not there:
                print("The system answers again.", flush=True)
            there = True
            if line:
                print(f"{time.strftime('%H:%M:%S')}  {line}", flush=True)
        except (httpx.HTTPError, KeyError, ValueError):
            if there:
                print("The system does not answer. Is it running? Trying again every 5 seconds.", flush=True)
            there = False
            await asyncio.sleep(5)


async def main(only_check: bool) -> int:
    s = BridgeSettings()  # type: ignore[call-arg]
    models = tuple(m.strip() for m in s.claude_models.split(",") if m.strip())
    plan = ClaudePlan(s.claude_bin, models, s.claude_calls_per_day)
    try:
        version = await plan.check()
    except PlanProblem as exc:
        print(exc)
        return 1
    print(
        f"Claude Code {version}, signed in with your subscription. At most {s.claude_calls_per_day} calls a day."
    )
    if only_check:
        return 0
    headers = {"authorization": f"Bearer {s.bridge_key}"}
    base = f"http://localhost:{s.port}"
    print("Waiting for questions. Stop with Ctrl+C.", flush=True)
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=60, trust_env=False) as http:
        tasks = [asyncio.create_task(keep_going(http, plan)) for _ in range(AT_ONCE)]
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, lambda: [t.cancel() for t in tasks])
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            print("\nStopped.")
        except WrongKey:
            for t in tasks:
                t.cancel()
            print("The system does not accept the key. BRIDGE_KEY in .env has changed since it was started.")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--check" in sys.argv[1:])))
```


**`scripts/claude.sh`**

```bash
#!/usr/bin/env bash
# Lets the agents use your Claude subscription. Sign in first: claude auth login
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m scout.claude.app "$@"
```


**`tests/unit/test_queue.py`**

```python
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
```


**`tests/integration/test_jobs.py`**

```python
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
```


**`tests/unit/test_claude_bridge.py`**

```python
"""How a question leaves Docker and the reply comes back, with an invented Claude."""

import asyncio
import time

import httpx
import pytest
from fakeredis import FakeAsyncRedis

from scout.agents import bridge
from scout.agents import llm as llm_module
from scout.agents.config import AgentSettings, settings
from scout.agents.llm import Llm, LlmUnavailable
from scout.agents.messages import Headlines
from scout.claude.app import WrongKey, one_round
from scout.common.contracts import ClaudeQuestion, ClaudeReply
from scout.common.resilience import CircuitBreaker

GOOD = {"notes": [{"id": 0, "kind": "results", "serious": False}]}


@pytest.fixture
def redis(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "claude-plan")
    monkeypatch.setattr(llm_module, "breaker", CircuitBreaker("llm-bridge-test", failure_threshold=3))
    return FakeAsyncRedis(decode_responses=True)


async def program(redis, *replies):
    """Stands in for scripts/claude.sh: answers as many questions as there are replies."""
    seen = []
    for reply in replies:
        q = ClaudeQuestion.model_validate(await bridge.next_question(redis, wait=5))
        seen.append(q)
        await bridge.bring_back(redis, q.id, reply)
    return seen


async def ask(llm, user="titles", **more):
    return await llm.ask(
        "headlines", "claude-haiku-5-5", "sort them", user, Headlines, **({"mine": True} | more)
    )


async def answered(redis, *replies, calls):
    await redis.set(bridge.PRESENT, 1)
    task = asyncio.create_task(program(redis, *replies))
    result = await calls
    return result, await asyncio.wait_for(task, 5)


async def test_question_and_reply(redis):
    reply = ClaudeReply(output=GOOD, input_tokens=500, output_tokens=30)
    got, seen = await answered(redis, reply, calls=ask(Llm(redis)))
    assert got.notes[0].kind == "results"
    assert (seen[0].system, seen[0].user, seen[0].effort) == ("sort them", "titles", "low")
    assert seen[0].json_schema["properties"].keys() == {"notes"}
    assert await Llm(redis).plan_calls_today() == 1 and await Llm(redis).spent_today() == 0


async def test_other_people_are_never_answered_through_the_subscription(redis):
    await redis.set(bridge.PRESENT, 1)
    with pytest.raises(LlmUnavailable, match="only its owner"):
        await ask(Llm(redis), mine=False)
    assert await redis.llen(bridge.WAITING) == 0


async def test_not_even_from_memory(redis):
    llm = Llm(redis)
    await answered(redis, ClaudeReply(output=GOOD), calls=ask(llm, keep_days=1))
    with pytest.raises(LlmUnavailable, match="only its owner"):
        await ask(llm, mine=False, keep_days=1)


async def test_the_same_question_is_asked_once(redis):
    seen = []

    async def record(call):
        seen.append(call.outcome)

    llm = Llm(redis, record)
    first, _ = await answered(redis, ClaudeReply(output=GOOD), calls=ask(llm, keep_days=1))
    assert await ask(llm, keep_days=1) == first
    assert seen == ["ok", "remembered"] and await llm.plan_calls_today() == 1
    with pytest.raises(LlmUnavailable):  # other data is another question
        await redis.delete(bridge.PRESENT)
        await ask(llm, "other titles", keep_days=1)


async def test_without_the_program_there_is_no_waiting(redis):
    start = time.monotonic()
    for _ in range(5):  # and it does not open the circuit: it works as soon as the program is there
        with pytest.raises(LlmUnavailable, match="not running"):
            await ask(Llm(redis))
    assert time.monotonic() - start < 1 and await Llm(redis).plan_calls_today() == 0
    await answered(redis, ClaudeReply(output=GOOD), calls=ask(Llm(redis)))


async def test_daily_number_of_calls(redis, monkeypatch):
    monkeypatch.setattr(settings, "claude_calls_per_day", 1)
    await answered(redis, ClaudeReply(output=GOOD), calls=ask(Llm(redis)))
    with pytest.raises(LlmUnavailable, match="daily number"):
        await ask(Llm(redis))


@pytest.mark.parametrize("output", [None, {}, {"notes": [{"id": 0, "kind": "invented", "serious": False}]}])
async def test_a_reply_of_the_wrong_form_is_refused(redis, output):
    await redis.set(bridge.PRESENT, 1)
    task = asyncio.create_task(program(redis, ClaudeReply(output=output)))
    with pytest.raises(LlmUnavailable, match="did not match"):
        await ask(Llm(redis))
    await task


async def test_an_error_is_passed_on(redis):
    await redis.set(bridge.PRESENT, 1)
    task = asyncio.create_task(
        program(redis, ClaudeReply(error="the usage limit of the subscription is reached"))
    )
    with pytest.raises(LlmUnavailable, match="usage limit"):
        await ask(Llm(redis))
    await task


async def test_late_and_uninvited_replies_are_dropped(redis):
    q = {"id": "0" * 36, "expires": time.time() - 1, "agent": "a", "model": "m"}
    await redis.rpush(bridge.WAITING, __import__("json").dumps(q))
    assert await bridge.next_question(redis, wait=0) is None  # nobody waits for it any more
    assert await bridge.bring_back(redis, "0" * 36, ClaudeReply(output=GOOD)) is False


# ---------- the program itself ----------
class Plan:
    def __init__(self):
        self.asked = []

    async def ask(self, q):
        self.asked.append(q)
        return ClaudeReply(output=GOOD, input_tokens=1, output_tokens=2)


def server(question, sent, status=200):
    def answer(request):
        if status != 200:
            return httpx.Response(status)
        if request.url.path == "/api/claude/next":
            return httpx.Response(200, json={"question": question})
        sent.append((request.url.path, request.content))
        return httpx.Response(200, json={"accepted": True})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://test")


async def test_one_round_of_the_program():
    q = ClaudeQuestion(id="1" * 36, expires=time.time() + 40, agent="planner", model="claude-haiku-5-5", effort="low",
                       system="secret instructions", user="secret question", schema={})  # fmt: skip
    sent, plan = [], Plan()
    line = await one_round(server(q.model_dump(by_alias=True), sent), plan)
    assert sent[0][0] == f"/api/claude/replies/{'1' * 36}" and plan.asked[0].user == "secret question"
    assert "planner" in line and "secret" not in line  # the terminal shows numbers, not contents
    assert await one_round(server(None, sent), plan) is None
    with pytest.raises(WrongKey):
        await one_round(server(None, sent, status=401), plan)


# ---------- settings ----------
def test_models_follow_the_provider(monkeypatch):
    for name in ("PLANNER_MODEL", "ANALYST_MODEL"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("LLM_PROVIDER", "claude-plan")
    s = AgentSettings()
    assert (s.planner_model, s.analyst_model) == ("claude-haiku-5-5", "claude-sonnet-5-6")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANALYST_MODEL", "claude-unknown-9")
    with pytest.raises(ValueError, match="no price"):
        AgentSettings()
```


**`tests/contract/test_claude_code.py`**

```python
	"""Runs the real `claude` command against a local imitation of the Claude API, with an invented login.
	
	  CLAUDE_BIN=$(which claude) pytest tests/contract/test_claude_code.py
	
	No question leaves your computer and nothing counts against your subscription. It checks what an update of
	Claude Code could change: the options, the form of the reply, and that nothing of your setup is sent along.
	"""
	
	import json
	import os
	import shutil
	import threading
	import time
	from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
	
	import pytest
	
	from scout.agents.messages import Explanation, Headlines, ScreenPlan
	from scout.claude.plan import ClaudePlan, PlanProblem
	from scout.common.contracts import ClaudeQuestion
	
	BINARY = os.environ.get("CLAUDE_BIN", "")
	pytestmark = pytest.mark.skipif(
	    not BINARY or not shutil.which(BINARY), reason="set CLAUDE_BIN to the claude command"
	)
	ANSWER = {"notes": [{"id": 0, "kind": "results", "serious": False}]}
	
	
	class Api(BaseHTTPRequestHandler):
	    protocol_version = "HTTP/1.1"
	    seen: list[dict] = []
	    status, answer, wait = 200, ANSWER, 0.0
	
	    def do_POST(self):
	        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
	        Api.seen.append(
	            body | {"login": self.headers.get("authorization"), "key": self.headers.get("x-api-key")}
	        )
	        time.sleep(Api.wait)
	        if Api.status != 200:
	            return self.send(
	                "application/json",
	                json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "no"}}),
	            )
	        used = {"input_tokens": 120, "cache_read_input_tokens": 80, "output_tokens": 1}
	        start = {
	            "id": "m",
	            "type": "message",
	            "role": "assistant",
	            "model": body["model"],
	            "content": [],
	            "stop_reason": None,
	            "stop_sequence": None,
	            "usage": used,
	        }
	        block = {"type": "tool_use", "id": "t1", "name": "StructuredOutput", "input": {}}
	        events = [
	            ("message_start", {"message": start}),
	            ("content_block_start", {"index": 0, "content_block": block}),
	            (
	                "content_block_delta",
	                {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(Api.answer)}},
	            ),
	            ("content_block_stop", {"index": 0}),
	            (
	                "message_delta",
	                {"delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 40}},
	            ),
	            ("message_stop", {}),
	        ]
	        self.send(
	            "text/event-stream",
	            "".join(f"event: {n}\ndata: {json.dumps({'type': n} | p)}\n\n" for n, p in events),
	        )
	
	    def send(self, kind, text):
	        self.send_response(Api.status)
	        self.send_header("content-type", kind)
	        self.send_header("content-length", str(len(text.encode())))
	        self.end_headers()
	        self.wfile.write(text.encode())
	
	    def log_message(self, *_):
	        pass
	
	
	@pytest.fixture
	def plan(tmp_path, monkeypatch):
	    Api.seen, Api.status, Api.answer, Api.wait = [], 200, ANSWER, 0.0
	    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
	    threading.Thread(target=server.serve_forever, daemon=True).start()
	    home = tmp_path / "home"
	    (home / ".claude").mkdir(parents=True)
	    # Your own setup, which must not reach the agents.
	    (home / ".claude/CLAUDE.md").write_text("PRIVATE-NOTES")
	    (home / ".claude/settings.json").write_text(
	        json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-from-settings"}})
	    )
	    monkeypatch.setenv("HOME", str(home))
	    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
	    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "invented-login")
	    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-would-be-billed")
	    more = {
	        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
	        "NO_PROXY": "127.0.0.1",
	        "no_proxy": "127.0.0.1",
	    }
	    yield ClaudePlan(BINARY, more_env=more)
	    server.shutdown()
	
	
	def question(schema=Headlines, seconds=30.0, model="claude-haiku-5-5"):
	    return ClaudeQuestion(id="1" * 36, expires=time.time() + seconds, agent="headlines", model=model, effort="low",
	                          system="SORT THEM", user="[titles] ₹", schema=schema.model_json_schema())  # fmt: skip
	
	
	async def test_version_and_login(plan, tmp_path):
	    with pytest.raises(PlanProblem, match="settings.json"):  # a key there would be billed for each call
	        await plan.check()
	    (tmp_path / "home/.claude/settings.json").unlink()
	    assert (await plan.check()).startswith("2.")
	    plan.env.pop("CLAUDE_CODE_OAUTH_TOKEN")
	    with pytest.raises(PlanProblem, match="claude auth login"):
	        await plan.check()
	    plan.binary = "claude-that-does-not-exist"
	    with pytest.raises(PlanProblem, match="not installed"):
	        await plan.check()
	
	
	async def test_question_and_reply(plan):
	    r = await plan.ask(question())
	    assert (r.output, r.error, r.input_tokens, r.output_tokens) == (ANSWER, "", 200, 40)
	    sent = Api.seen[0]
	    assert (
	        sent["login"] == "Bearer invented-login" and sent["key"] is None
	    )  # the subscription, not a billed key
	    assert sent["model"] == "claude-haiku-5-5" and sent["output_config"]["effort"] == "low"
	    assert "SORT THEM" in json.dumps(sent["system"]) and "[titles] ₹" in json.dumps(
	        sent["messages"], ensure_ascii=False
	    )
	    assert "PRIVATE-NOTES" not in json.dumps(sent)
	    usable = {t["name"] for t in sent["tools"]} - {"StructuredOutput", "DeferredToolPlaceholder"}
	    assert usable == set()  # no shell, no files, no web
	
	
	@pytest.mark.parametrize("schema", [ScreenPlan, Explanation, Headlines])
	async def test_our_schemas_are_accepted(plan, schema):
	    await plan.ask(question(schema))
	    assert Api.seen, "Claude Code refused the schema before it asked"
	
	
	async def test_an_answer_of_the_wrong_form_is_an_error(plan):
	    Api.answer = {"notes": "none"}
	    assert (await plan.ask(question(seconds=20))).error
	
	
	async def test_a_usage_limit_stops_further_questions_for_a_while(plan):
	    Api.status = 429
	    first = await plan.ask(question())
	    asked = len(Api.seen)
	    second = await plan.ask(question())
	    assert "usage limit" in first.error and second.error == first.error and len(Api.seen) == asked
	
	
	async def test_a_slow_answer_is_given_up(plan):
	    Api.wait = 10
	    start = time.monotonic()
	    assert "in time" in (await plan.ask(question(seconds=3))).error and time.monotonic() - start < 6
	
	
	async def test_limits_of_this_computer(plan):
	    assert "not allowed" in (await plan.ask(question(model="claude-fable-5-2"))).error
	    plan.calls_per_day = 1
	    await plan.ask(question())
	    assert "daily number" in (await plan.ask(question())).error
	    assert len(Api.seen) == 1
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q tests/unit/test_queue.py tests/unit/test_claude_bridge.py
.venv/bin/python -m pytest -q -m integration tests/integration/test_jobs.py
```

Expected: `16 passed` and then `7 passed`.

**If you have Claude Code already,** this runs the real command against an imitation of its API. No question leaves your computer:

```bash
chmod +x scripts/claude.sh
CLAUDE_BIN=$(which claude) .venv/bin/python -m pytest -q tests/contract/test_claude_code.py
```

Expected: `9 passed`. Without it, do this in step 16.

## Try it alone

**The API without a worker.** Terminal 1:

```bash
.venv/bin/python scripts/alone.py db
.venv/bin/python scripts/alone.py agents
```

Terminal 2. Run the same line twice:

```bash
.venv/bin/python scripts/alone.py call agents POST /v1/research \
  '{"question": "golden cross", "owner": "me", "may_see_holdings": false, "idempotency_key": "first-try-1"}'
```

Both answers have the same `job_id`, because the key is the same. Look at the job, with your own number:

```bash
.venv/bin/python scripts/alone.py call agents GET /v1/research/JOB_ID
```

Its status is `queued`, since nobody works yet.

**The worker without its neighbours.** Terminal 3:

```bash
.venv/bin/python scripts/alone.py worker
```

Look at the job again: `failed`, with the reason "A service was unavailable. Please try again." The worker survives, and the message is clear.

**All together.** Start market data (with `load`) and the screener as in step 7, wait 30 seconds, and ask with a new key. Now the status becomes `done`, and `messages` holds the conversation of the agents.

**Experiment:** stop the worker, ask three questions, start it again. It answers all three.

## If it fails

| You see | Do this |
|---|---|
| `Connection refused … 56379` | The throwaway Redis is not running: `docker compose -f docker-compose.test.yml up -d --wait` |
| HTTP 422 | A value is missing in the request; the answer names it |
| `Address already in use … 9100` | A second worker is running on this computer. Stop one |

## Done

```bash
git add . && git commit -m "Step 9: queue and worker"
```
