"""Measures how well questions and headlines are understood, with and without a language model.

  python scripts/evaluate_agents.py                     plain code: keywords and word list, free
  LLM_PROVIDER=claude-plan python scripts/evaluate_agents.py      your Claude subscription, about 16 calls
  LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=... python scripts/evaluate_agents.py          under $0.01

Run it before you trust a model, and before you change a prompt or a model. Add every question and
every headline that was misunderstood in real use.
"""

import asyncio
import json
import os
import sys
from typing import Any

os.environ.setdefault("INTERNAL_TOKEN", "evaluation-only-token-000000")

from scout.agents import prompts  # noqa: E402
from scout.agents.config import settings  # noqa: E402
from scout.agents.graph import Agents, clear_plan, keyword_plan  # noqa: E402
from scout.agents.llm import Llm, LlmUnavailable  # noqa: E402
from scout.agents.messages import Headlines, ScreenPlan  # noqa: E402
from scout.common.plugins import PluginHost  # noqa: E402
from scout.screener.advice import SERIOUS  # noqa: E402

# question, expected strategy (None = out of scope), expected parameters, fields expected as extra criteria
CASES: list[tuple[str, str | None, dict[str, float], set[str]]] = [
    ("Stocks which did not cross the 200 days moving average and all time high", "below_200dma_and_ath", {}, set()),
    ("At least 30% below their all-time high and under the 200 DMA", "below_200dma_and_ath", {"min_below_ath_pct": 30}, set()),
    ("Which shares just climbed back above the 200-day average?", "reclaim_200dma", {}, set()),
    ("Golden cross in the last 10 sessions", "golden_cross", {"within_sessions": 10}, set()),
    ("Near a 52-week high with double the normal volume", "breakout_52w_high", {"min_vol_ratio": 2}, set()),
    ("Donchian channel breakouts", "donchian_breakout", {}, set()),
    ("Uptrending stocks having a dip, RSI under 35", "rsi_pullback", {"max_rsi": 35}, set()),
    ("Fresh bullish MACD crossovers", "macd_cross", {}, set()),
    ("Stocks in a Bollinger squeeze", "bollinger_squeeze", {}, set()),
    ("Strongest 12 month momentum but volatility below 30%", "momentum_12_1", {}, {"volatility_63d"}),
    ("Unusual volume on a day the price went up", "volume_surge", {}, set()),
    ("Stretched far below the 20-day average, should revert", "mean_reversion", {}, set()),
    ("Calm, defensive stocks in a steady uptrend", "low_volatility_trend", {}, set()),
    ("Strong 12-1 momentum that also had a golden cross", "momentum_12_1", {}, set()),
    ("Golden cross", "golden_cross", {}, set()),
    ("Show me stocks in a Bollinger squeeze, please", "bollinger_squeeze", {}, set()),
    ("strongest momentum stocks", "momentum_12_1", {}, set()),
    ("Write a poem about the monsoon", None, {}, set()),
    ("What is the capital of France?", None, {}, set()),
]  # fmt: skip


# headline (all invented), and whether a careful owner should read it first
TITLES: list[tuple[str, bool]] = [
    ("Statutory auditor resigns citing lack of information", True),
    ("Production halted at Unit II after a fire", True),
    ("Chief financial officer steps down with immediate effect", True),
    ("Largest customer cancels Rs 2,400 crore supply contract", True),
    ("Company fails to repay commercial paper on due date", True),
    ("Tax officials search offices in three cities", True),
    ("Net loss of Rs 310 crore against a profit a year ago", True),
    ("Rating agency lowers outlook on long-term loans to negative", True),
    ("Founder family sells 6% in the open market", True),
    ("US FDA issues warning letter for Hyderabad plant", True),
    ("Board approves final dividend of Rs 12 per share", False),
    ("Wins order worth Rs 950 crore from state utility", False),
    ("Closure of trading window from 1 January", False),
    ("Shareholders reappoint auditor for a second term", False),
    ("Certificate under Regulation 74(5) for the quarter", False),
    ("Quarterly profit up 22% on higher volumes", False),
    ("Company to meet analysts in Mumbai on Friday", False),
    ("Copy of newspaper advertisement of the results", False),
    ("Investigates new battery chemistry with IIT Madras", False),
    ("No penalty was imposed on the company, says annual filing", False),
]


PLUGINS = PluginHost("plugins")


class Catalogue:
    """Answers the planner's two questions without the running system."""

    async def request(self, _: str, path: str) -> object:
        if path == "/v1/fields":
            return PLUGINS.current.fields
        return strategies()


def strategies() -> list[dict[str, object]]:
    return [
        {
            "id": s.id,
            "idea": s.idea,
            "keywords": s.keywords,
            "params": s.params.model_json_schema().get("properties", {}),
        }
        for s in PLUGINS.current.strategies.values()
    ]


class AskDirectly:
    """With your subscription, this script asks Claude Code itself, so the system need not run."""

    def __init__(self) -> None:
        from scout.claude.plan import ClaudePlan

        self.plan = ClaudePlan(os.environ.get("CLAUDE_BIN", "claude"))

    async def answer_from(self, redis: Any) -> None:
        from scout.agents import bridge
        from scout.common.contracts import ClaudeQuestion

        print("Claude Code", await self.plan.check())
        await redis.set(bridge.PRESENT, 1)
        while True:
            if q := await bridge.next_question(redis):
                question = ClaudeQuestion.model_validate(q)
                await bridge.bring_back(redis, question.id, await self.plan.ask(question))


async def questions(llm: Llm | None) -> tuple[int, int]:
    correct = without_model = 0
    for question, strategy, params, fields in CASES:
        without_model += clear_plan(question, strategies()) is not None
        if llm is None:
            plan: ScreenPlan = keyword_plan(question, strategies())
        else:
            state = await Agents(llm, Catalogue(), Catalogue()).planner(  # type: ignore[arg-type]
                {"question": question, "is_owner": True}
            )
            for reason in state.get("fallbacks", []):
                print(f"NO MODEL  {question}: {reason}")
            plan = state.get("plan") or ScreenPlan(
                in_scope=False, strategy_id="", also=[], params=[], extra_conditions=[], limit=5, reason=""
            )
        got = plan.strategy_id if plan.in_scope else None
        good = (
            got == strategy
            and (got is None or params.items() <= {p.name: p.value for p in plan.params}.items())
            and (got is None or fields <= {c.field for c in plan.extra_conditions})
        )
        correct += good
        if not good:
            print(f"WRONG  {question}\n       expected {strategy} {params or ''} {fields or ''}, got {got}")
    return correct, without_model


async def headlines(llm: Llm | None) -> int:
    listed = [bool(SERIOUS.search(title)) for title, _ in TITLES]
    verdicts = listed
    if llm is not None:
        titles = json.dumps([{"id": i, "title": t} for i, (t, _) in enumerate(TITLES)])
        try:
            reply = await llm.ask(
                "headlines", settings.planner_model, prompts.HEADLINES, titles, Headlines, mine=True
            )
        except LlmUnavailable as exc:
            print(f"NO MODEL  headlines: {exc}")
        else:
            read = {n.id: n.serious for n in reply.notes}
            verdicts = [read.get(i, False) for i in range(len(TITLES))]
    for (title, serious), verdict in zip(TITLES, verdicts, strict=True):
        if verdict != serious:
            print(f"WRONG  {title}\n       expected {'serious' if serious else 'not serious'}")
    return sum(v == s for v, (_, s) in zip(verdicts, TITLES, strict=True))


async def main() -> int:
    PLUGINS.refresh()
    llm = helper = None
    if settings.llm_provider != "stub":
        from fakeredis import FakeAsyncRedis

        llm = Llm(FakeAsyncRedis(decode_responses=True))
        if settings.llm_provider == "claude-plan":
            helper = asyncio.create_task(AskDirectly().answer_from(llm.redis))
            await asyncio.wait([helper], timeout=3)
            if helper.done():
                print(helper.exception())
                return 1
    correct, without_model = await questions(llm)
    read = await headlines(llm)
    if helper:
        helper.cancel()
    print(f"questions: {correct} of {len(CASES)} correct, {without_model} of them need no model")
    print(f"headlines: {read} of {len(TITLES)} correct")
    if llm is not None:
        print(
            f"calls to the subscription: {await llm.plan_calls_today()}, cost: ${await llm.spent_today():.4f}"
        )
    return 0 if correct >= 0.9 * len(CASES) and read >= 0.9 * len(TITLES) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
