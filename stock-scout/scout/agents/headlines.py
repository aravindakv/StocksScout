"""Lets the language model read headlines once each, when no question is waiting.

A word list marks serious headlines too, but it knows only words: it misses "Unit II shut after fire" and
stops at "Auditor reappointed". The model reads better. Its verdict can only add a warning. It never
takes one away and never adds a point to a score, so a wrong or manipulated verdict cannot talk
anyone into a purchase.
"""

import json
from typing import Any

import structlog
from redis.asyncio import Redis

from scout.agents import bridge, prompts
from scout.agents.config import settings
from scout.agents.llm import Llm, LlmUnavailable
from scout.agents.messages import Headlines
from scout.common.resilience import CircuitOpenError, ResilientClient, UpstreamError

log = structlog.get_logger()
AT_ONCE = 40  # headlines in one call: the instructions are then paid for once, not 40 times
PAUSE, REST_SECONDS, RETRY_SECONDS = "headlines:pause", 60, 600


async def read_some(llm: Llm, market: ResilientClient, redis: Redis) -> int:
    """Reads up to 40 new headlines. Returns how many. Only one worker does this at a time."""
    if settings.llm_provider == "claude-plan" and not await bridge.connected(redis):
        return 0
    if not llm.enabled or not await redis.set(PAUSE, 1, nx=True, ex=RETRY_SECONDS):
        return 0
    try:
        waiting: list[dict[str, Any]] = await market.request(
            "GET", "/v1/news/unread", params={"limit": AT_ONCE}
        )
        if not waiting:
            await redis.expire(PAUSE, REST_SECONDS)
            return 0
        # Equal titles are asked once, for example a notice that concerns two companies.
        titles = list(dict.fromkeys(n["title"] for n in waiting))
        reply = await llm.ask(
            "headlines", settings.planner_model, prompts.HEADLINES,
            json.dumps([{"id": i, "title": t} for i, t in enumerate(titles)], ensure_ascii=False),
            Headlines, mine=True,
        )  # fmt: skip
        verdict = {titles[n.id]: n for n in reply.notes if 0 <= n.id < len(titles)}
        labels = [
            # A headline that the model left out counts as read, or it would be asked for ever.
            {"id": n["id"], "kind": v.kind if v else "other", "serious": v.serious if v else False}
            for n in waiting
            for v in [verdict.get(n["title"])]
        ]
        await market.request("PUT", "/v1/news/labels", json=labels)
        # More may be waiting: carry on at the next quiet moment.
        await redis.delete(PAUSE)
        log.info("headlines_read", count=len(labels), serious=sum(x["serious"] for x in labels))
        return len(labels)
    except (UpstreamError, CircuitOpenError) as exc:  # market data is restarting
        await redis.expire(PAUSE, REST_SECONDS)
        log.info("headlines_not_read", reason=str(exc))
        return 0
    except LlmUnavailable as exc:
        log.info("headlines_not_read", reason=str(exc))  # the word list still works; try again later
        return 0
