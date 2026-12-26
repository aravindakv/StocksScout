"""Language model access: one place for provider, limits, memory, circuit breaker and cost.

The cheapest call is the one that is not made. So `ask` first looks whether the same question about
the same data was answered before, and callers skip it when plain code knows the answer.
"""

import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Any

import structlog
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis

from scout.agents import bridge
from scout.agents.config import settings
from scout.common.resilience import CircuitBreaker, CircuitOpenError

log = structlog.get_logger()
breaker = CircuitBreaker("llm", failure_threshold=3, reset_seconds=60)
CALLS = Counter("llm_calls_total", "Calls to the language model", ["agent", "model", "outcome"])
SECONDS = Histogram("llm_call_seconds", "Duration of a call", ["agent"], buckets=(1, 2, 4, 8, 15, 30, 45))
TOKENS = Counter("llm_tokens_total", "Tokens", ["agent", "model", "direction"])
COST = Counter("llm_cost_usd_total", "Cost in US dollars", ["agent", "model"])
# How long the model may think before it answers. Sorting text needs little of it.
EFFORT = {"planner": "low", "headlines": "low", "analyst": "low", "explainer": "medium"}


@dataclass(frozen=True)
class Call:
    """The record of one call. It holds no text: the messages of the job show what was said."""

    agent: str
    model: str
    prompt_version: str  # fingerprint of the instructions, so a change in quality can be traced to them
    outcome: str  # ok, remembered, not needed, or the reason why there was no answer
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    latency_ms: int


Record = Callable[[Call], Awaitable[None]]


async def ignore(_: Call) -> None:
    pass


class LlmUnavailable(Exception):
    """No answer from the model. Callers fall back to the deterministic path."""


@dataclass
class Use:
    tokens_in: int = 0
    tokens_out: int = 0
    millionths: int = 0  # of a US dollar


class Llm:
    def __init__(self, redis: Redis, record: Record = ignore) -> None:
        self.redis, self.record = redis, record

    @property
    def enabled(self) -> bool:
        return settings.llm_provider != "stub"

    @staticmethod
    def _today(what: str) -> str:
        return f"{what}:{datetime.now(UTC):%Y-%m-%d}"

    async def spent_today(self) -> Decimal:
        return Decimal(str(await self.redis.get(self._today("llm-spend")) or 0)) / 1_000_000

    async def plan_calls_today(self) -> int:
        return int(await self.redis.get(self._today("claude-calls")) or 0)

    async def ask[T: BaseModel](
        self,
        agent: str,
        model: str,
        system: str,
        user: str,
        schema: type[T],
        *,
        mine: bool,
        keep_days: float = 0,
    ) -> T:
        """`mine` says that the owner of this installation asks. A Claude subscription may answer only
        its owner, so for everybody else it counts as unavailable. With `keep_days`, the same question
        about the same data is answered from memory."""
        if not self.enabled:
            raise LlmUnavailable("stub mode")
        if settings.llm_provider == "claude-plan" and not mine:
            raise LlmUnavailable("the Claude subscription answers only its owner")
        use, outcome, start = Use(), "ok", time.perf_counter()
        shape = json.dumps(schema.model_json_schema(), sort_keys=True)
        name = "llm-memory:" + hashlib.sha256("\0".join((model, system, user, shape)).encode()).hexdigest()
        try:
            if keep_days and (old := await self.redis.get(name)):
                outcome = "remembered"
                return schema.model_validate_json(old)
            if settings.llm_provider == "claude-plan":
                reply = await self._ask_plan(agent, model, system, user, schema, use)
            else:
                reply = await self._ask_api(agent, model, system, user, schema, use)
            if keep_days:
                await self.redis.set(name, reply.model_dump_json(), ex=int(keep_days * 86_400))
            return reply
        except LlmUnavailable as exc:
            outcome = str(exc)
            raise
        finally:
            await self._note(agent, model, system, outcome, use, time.perf_counter() - start)

    async def not_needed(self, agent: str) -> None:
        """Counts a question that plain code could answer, so that the System page can show the saving."""
        if self.enabled:
            await self._note(agent, "none needed", "", "not needed", Use(), 0)

    # ---------- your Claude subscription ----------
    async def _ask_plan[T: BaseModel](
        self, agent: str, model: str, system: str, user: str, schema: type[T], use: Use
    ) -> T:
        key = self._today("claude-calls")
        calls = await self.redis.incr(key)
        await self.redis.expire(key, 172_800)
        try:
            if calls > settings.claude_calls_per_day:
                raise bridge.NoReply("daily number of calls reached")
            # A program that was never started is not a fault that needs time to heal.
            with breaker.guard(lambda e: "not running" not in str(e)):
                reply = await bridge.ask(
                    self.redis, settings.llm_timeout_seconds, agent=agent, model=model, effort=EFFORT[agent],
                    system=system, user=user, schema=schema.model_json_schema(),
                )  # fmt: skip
        except CircuitOpenError as exc:
            await self.redis.decr(key)
            raise LlmUnavailable("circuit open") from exc
        except bridge.NoReply as exc:
            if "not running" in str(exc) or "number of calls" in str(exc):
                await self.redis.decr(key)  # nothing was sent
            raise LlmUnavailable(str(exc)) from exc
        use.tokens_in, use.tokens_out = reply.input_tokens, reply.output_tokens
        try:  # checked here again: what comes from outside is never trusted
            return schema.model_validate(reply.output)
        except ValidationError as exc:
            raise LlmUnavailable("the reply did not match the schema") from exc

    # ---------- an API that bills each call ----------
    async def _ask_api[T: BaseModel](
        self, agent: str, model: str, system: str, user: str, schema: type[T], use: Use
    ) -> T:
        price_in, price_out = settings.price_table[model]
        key = self._today("llm-spend")
        # Reserve the most this call can cost BEFORE sending it, so that parallel jobs cannot
        # overspend together. Four characters per token is the usual estimate; three is cautious.
        worst = int((len(system) + len(user)) / 3 * float(price_in)) + 1
        worst += int(settings.max_output_tokens * price_out)
        total = await self.redis.incrby(key, worst)  # in millionths of a dollar
        await self.redis.expire(key, 172_800)
        use.millionths = worst
        try:
            if total > settings.daily_budget_usd * 1_000_000:
                use.millionths = 0
                raise LlmUnavailable("daily budget reached")
            try:
                with breaker.guard():
                    reply = await _model(model, schema, EFFORT[agent]).ainvoke(
                        [("system", system), ("user", user)]
                    )
            except CircuitOpenError as exc:
                use.millionths = 0  # nothing was sent
                raise LlmUnavailable("circuit open") from exc
            except Exception as exc:
                # The type only: provider messages can repeat parts of the request. The reservation
                # stays, because a call that failed half way may have been billed.
                raise LlmUnavailable(type(exc).__name__) from exc
            if usage := getattr(reply["raw"], "usage_metadata", None):
                use.tokens_in, use.tokens_out = usage["input_tokens"], usage["output_tokens"]
                use.millionths = int(use.tokens_in * price_in + use.tokens_out * price_out) + 1
            if reply["parsed"] is None:
                raise LlmUnavailable("the reply did not match the schema")
            return reply["parsed"]
        finally:
            await self.redis.incrby(key, use.millionths - worst)

    async def _note(
        self, agent: str, model: str, system: str, outcome: str, use: Use, seconds: float
    ) -> None:
        CALLS.labels(agent, model, outcome).inc()
        if outcome not in ("remembered", "not needed"):
            SECONDS.labels(agent).observe(seconds)
        TOKENS.labels(agent, model, "input").inc(use.tokens_in)
        TOKENS.labels(agent, model, "output").inc(use.tokens_out)
        COST.labels(agent, model).inc(use.millionths / 1e6)
        version = hashlib.sha256(system.encode()).hexdigest()[:12] if system else "-"
        cost = Decimal(use.millionths) / 1_000_000
        call = Call(
            agent, model, version, outcome, use.tokens_in, use.tokens_out, cost, round(seconds * 1000)
        )
        log.info("llm_call", **asdict(call) | {"cost_usd": float(cost)})
        try:
            await self.record(call)
        except Exception:  # losing a statistic must not lose the answer
            log.exception("llm_call_not_recorded")


@lru_cache
def _model(name: str, schema: type[BaseModel], effort: str) -> Any:
    from langchain.chat_models import init_chat_model  # imported late: stub mode does not need it

    more: dict[str, Any] = {"reasoning_effort": effort} if settings.llm_provider == "anthropic" else {}
    chat = init_chat_model(
        name,
        model_provider=settings.llm_provider,
        timeout=settings.llm_timeout_seconds,
        max_retries=1,
        max_tokens=settings.max_output_tokens,
        **more,
    )
    return chat.with_structured_output(schema, method="json_schema", include_raw=True)
