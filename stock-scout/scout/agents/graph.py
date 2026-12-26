"""The agent graph: guard -> planner -> screener -> portfolio -> analyst <-> critic -> composer.

The planner and the analyst use a language model. The other agents are ordinary code. Each of the
two has a deterministic fallback, so a question gets an answer even when the model is unavailable.
The planner calls the model only if the words of the question do not name a strategy by themselves.
"""

import json
import operator
import re
from typing import Annotated, Any, TypedDict

import structlog
from langgraph.graph import END, START, StateGraph
from prometheus_client import Counter
from pydantic import ValidationError

from scout.agents import prompts
from scout.agents.config import settings
from scout.agents.guardrails import DISCLAIMER, check_analysis, check_question
from scout.agents.llm import Llm, LlmUnavailable
from scout.agents.messages import Analysis, Message, Review, ScreenPlan, StockNote
from scout.common.contracts import ScreenRequest, ScreenResult, ScreenRow, StrategyPart
from scout.common.resilience import CircuitOpenError, ResilientClient, UpstreamError

log = structlog.get_logger()
GROUNDING = Counter("grounding_checks_total", "Texts checked against the data", ["result"])


PLAN_KEPT_DAYS = 30  # the same question means the same, until a strategy or a field changes
TEXT_KEPT_DAYS = 3  # new prices are new data, so in practice a text lives until the next evening


class State(TypedDict, total=False):
    question: str
    may_see_holdings: bool
    is_owner: bool
    messages: Annotated[list[Message], operator.add]  # each node adds to the list
    refusal: str
    plan: ScreenPlan
    strategies: list[dict[str, Any]]
    result: ScreenResult
    held: list[str]
    analysis: Analysis
    review: Review
    revisions: int
    fallbacks: Annotated[list[str], operator.add]
    answer: dict[str, Any]


def message(sender: str, recipient: str, kind: str, payload: Any) -> dict[str, list[Message]]:
    body = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
    return {"messages": [Message(sender=sender, recipient=recipient, kind=kind, payload=body)]}  # type: ignore[arg-type]


class Agents:
    def __init__(self, llm: Llm, screener: ResilientClient, market: ResilientClient) -> None:
        self.llm, self.screener_api, self.market_api = llm, screener, market

    # ---- guard ----
    async def guard(self, s: State) -> dict[str, Any]:
        if reason := check_question(s["question"]):
            return {"refusal": reason, **message("guard", "composer", "refused", {"reason": reason})}
        return message("guard", "planner", "question", {"question": s["question"]})

    # ---- planner ----
    async def planner(self, s: State) -> dict[str, Any]:
        strategies = await self.screener_api.request("GET", "/v1/strategies")
        fields = await self.screener_api.request("GET", "/v1/fields")
        fallback: list[str] = []
        try:
            if plan := clear_plan(s["question"], strategies):
                await self.llm.not_needed("planner")
                return {
                    "plan": plan,
                    "strategies": strategies,
                    **message("planner", "screener", "plan", plan),
                }
            system = prompts.PLANNER.format(
                strategies="\n".join(
                    f"- {x['id']}: {x['idea']} params: "
                    + json.dumps(
                        {k: [v.get("default"), v.get("description")] for k, v in x["params"].items()}
                    )
                    for x in strategies
                ),
                fields="\n".join(f"- {k}: {v}" for k, v in fields.items()),
            )
            plan = await self.llm.ask(
                "planner", settings.planner_model, system, " ".join(s["question"].split()), ScreenPlan,
                mine=s.get("is_owner", False), keep_days=PLAN_KEPT_DAYS,
            )  # fmt: skip
            known = {x["id"]: x["params"] for x in strategies}
            if plan.strategy_id not in known:
                raise LlmUnavailable("unknown strategy")
            # Drop invented parameters instead of failing the whole request.
            plan.params = [p for p in plan.params if p.name in known[plan.strategy_id]]
            plan.also = [x for x in dict.fromkeys(plan.also) if x in known and x != plan.strategy_id][:3]
        except LlmUnavailable as exc:
            plan, fallback = keyword_plan(s["question"], strategies), [f"planner: {exc}"]
        if not plan.in_scope:
            reason = "I can only screen NSE stocks. Try: strong uptrends with a short-term dip."
            return {
                "refusal": reason,
                "fallbacks": fallback,
                **message("planner", "composer", "refused", plan),
            }
        return {
            "plan": plan, "strategies": strategies, "fallbacks": fallback,
            **message("planner", "screener", "plan", plan),
        }  # fmt: skip

    # ---- screener ----
    async def screener(self, s: State) -> dict[str, Any]:
        plan = s["plan"]
        try:
            request = ScreenRequest(
                strategy_id=plan.strategy_id,
                more=[StrategyPart(strategy_id=x) for x in plan.also],
                need=1 + len(plan.also),
                params={p.name: int(p.value) if p.value.is_integer() else p.value for p in plan.params},
                extra_rules=[c.model_dump(exclude_none=True) for c in plan.extra_conditions],  # type: ignore[misc]
                limit=max(1, min(plan.limit, settings.max_picks)),
            )
            body = await self.screener_api.request(
                "POST",
                "/v1/screens",
                json=request.model_dump(mode="json", exclude_none=True),
                idempotent=True,
            )
        except (ValidationError, UpstreamError) as exc:
            if isinstance(exc, UpstreamError) and exc.status != 422:
                raise
            detail = exc.detail if isinstance(exc, UpstreamError) else "please state them more simply"
            reason = f"Those criteria cannot be used: {detail}"
            return {"refusal": reason, **message("screener", "composer", "rejected", {"reason": reason})}
        result = ScreenResult(**body)
        return {"result": result, **message("screener", "portfolio", "result", result)}

    # ---- portfolio ----
    async def portfolio(self, s: State) -> dict[str, Any]:
        """Marks stocks that are already held. Only the symbols leave this method: quantities and
        values are neither stored in the messages nor sent to the language model."""
        if not s.get("may_see_holdings", False):  # the person who asked may not know what is held
            return {"held": [], **message("portfolio", "analyst", "not_allowed", {"symbols": []})}
        try:
            held = {h["symbol"] for h in await self.market_api.request("GET", "/v1/holdings")}
        except (UpstreamError, CircuitOpenError):
            log.warning("holdings_unavailable")
            return {"held": [], "fallbacks": ["portfolio: holdings unavailable"]}
        both = [r.symbol for r in s["result"].rows if r.symbol in held]
        return {"held": both, **message("portfolio", "analyst", "already_held", {"symbols": both})}

    # ---- analyst ----
    async def analyst(self, s: State) -> dict[str, Any]:
        result, review = s["result"], s.get("review")
        risk = " ".join(dict.fromkeys(p.risk for p in result.parts))
        round_ = s.get("revisions", 0) + (1 if review else 0)
        fallback: list[str] = []
        if not result.rows or round_ > settings.max_revisions:
            analysis = template_analysis(result, s["held"], risk)
            fallback = ["analyst: text did not pass the checks"] if result.rows else []
        else:
            data = {
                "strategy": result.strategy_name, "strategy_risk": risk, "params": result.params,
                "parts": [p.model_dump(include={"name", "params", "matched"}) for p in result.parts],
               
                "matched": result.matched, "universe_size": result.universe_size,
                "stocks": [stock_facts(r, held=r.symbol in s["held"]) for r in result.rows],
            }  # fmt: skip
            user = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
            if review:
                user += "\n\nYour previous draft was rejected. Fix these problems:\n- " + "\n- ".join(
                    review.problems
                )
            try:
                analysis = await self.llm.ask(
                    "analyst", settings.analyst_model, prompts.ANALYST, user, Analysis,
                    mine=s.get("is_owner", False), keep_days=TEXT_KEPT_DAYS,
                )  # fmt: skip
            except LlmUnavailable as exc:
                analysis, fallback = template_analysis(result, s["held"], risk), [f"analyst: {exc}"]
        return {
            "analysis": analysis, "revisions": round_, "fallbacks": fallback,
            **message("analyst", "critic", "analysis", analysis),
        }  # fmt: skip

    # ---- critic ----
    async def critic(self, s: State) -> dict[str, Any]:
        problems = check_analysis(s["analysis"], s["result"])
        GROUNDING.labels("rejected" if problems else "passed").inc()
        review = Review(approved=not problems, problems=problems[:12])
        # The text template is built from the result itself, so it is always the last round.
        to = "composer" if review.approved or s["revisions"] > settings.max_revisions else "analyst"
        return {"review": review, **message("critic", to, "review", review)}

    # ---- composer ----
    async def _advice(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """Label and score from the fixed rules, only for the owner. The model neither sees nor makes them.
        An answer without suggestions is better than none."""
        if not symbols:
            return {}
        try:
            body = await self.screener_api.request(
                "POST", "/v1/advice", json={"scope": "symbols", "symbols": symbols}, idempotent=True
            )
        except (UpstreamError, CircuitOpenError):
            return {}
        return {r["symbol"]: {"suggestion": r["suggestion"], "score": r["score"]} for r in body["rows"]}

    async def composer(self, s: State) -> dict[str, Any]:
        if reason := s.get("refusal"):
            return {"answer": {"status": "refused", "reason": reason}}
        result, analysis = s["result"], s["analysis"]
        notes = {n.symbol: n for n in analysis.notes}
        advice = await self._advice([r.symbol for r in result.rows]) if s.get("may_see_holdings") else {}
        return {
            "answer": {
                "status": "done",
                "summary": analysis.summary,
                "why_this_strategy": s["plan"].reason,
                "extra_conditions": [c.model_dump(exclude_none=True) for c in s["plan"].extra_conditions],
                "stocks": [
                    r.model_dump()
                    | {
                        "why_listed": notes[r.symbol].why_listed,
                        "watch_out": notes[r.symbol].watch_out,
                        "already_held": r.symbol in s["held"],
                        "suggestion": advice.get(r.symbol),
                    }
                    for r in result.rows
                ],
                "screen": result.model_dump(mode="json", exclude={"rows"}),
                "fallbacks": s.get("fallbacks", []),
                "disclaimer": DISCLAIMER,
            }
        }


def stock_facts(row: ScreenRow, *, held: bool) -> dict[str, Any]:
    """What the model needs about one stock, and nothing else: rounded figures, no empty ones."""
    metrics = {k: round(v, 2) for k, v in row.metrics.items() if v is not None}
    return {"symbol": row.symbol, "rank": row.rank, "metrics": metrics, "already_held": held}


def template_analysis(result: ScreenResult, held: list[str], risk: str) -> Analysis:
    """Text built only from the result. Used when the model is unavailable or keeps failing the checks."""
    notes = []
    for r in result.rows:
        figures = ", ".join(f"{k} {v:,.2f}" for k, v in list(r.metrics.items())[:4] if v is not None)
        extra = " You already hold this stock." if r.symbol in held else ""
        notes.append(
            StockNote(symbol=r.symbol, why_listed=f"Met every criterion: {figures}.", watch_out=risk + extra)
        )
    summary = (
        f"{result.matched} of {result.universe_size} stocks matched. Ranked by {result.rank_by}."
        if result.rows
        else "No stock matched. Try looser criteria."
    )
    return Analysis(summary=summary, notes=notes)


def covered(x: dict[str, Any], question: str) -> set[int]:
    """The letters of the question that the keywords of a strategy explain."""
    return {i for k in x["keywords"] for m in re.finditer(k, question, re.I) for i in range(*m.span())}


# Words that ask for a list and say nothing about which stocks. Not here: "not", "below", numbers.
SAYS_NOTHING = re.compile(
    r"(a|an|the|me|my|i|is|are|in|on|with|that|which|what|of|for|have|has|had|please|now|today|some|all|any|"
    r"stocks?|shares?|compan(y|ies)|nse|indian|show|find|list|give|get|want|see|screen|search|look(ing)?)",
    re.I,
)


def clear_plan(question: str, strategies: list[dict[str, Any]]) -> ScreenPlan | None:
    """The plan for a question whose words name exactly one strategy and ask for nothing else. Such a
    question needs no language model. A single word that is not understood is enough to ask the model."""
    hits = [(x, spots) for x in strategies if (spots := covered(x, question))]
    if len(hits) != 1:
        return None
    x, spots = hits[0]
    rest = "".join(" " if i in spots else c for i, c in enumerate(question))
    if any(not SAYS_NOTHING.fullmatch(word) for word in re.findall(r"[^\W_]+", rest)):
        return None
    return ScreenPlan(
        in_scope=True, strategy_id=x["id"], also=[], params=[], extra_conditions=[], limit=5,
        reason="Your words name this strategy, so no language model was needed. It runs with its default settings.",
    )  # fmt: skip


def keyword_plan(question: str, strategies: list[dict[str, Any]]) -> ScreenPlan:
    """Planner without a model. Each strategy brings its own keywords; the one whose keywords cover
    most of the question wins, and it runs with its default settings."""
    best = max(
        sorted(strategies, key=lambda x: x["id"]), key=lambda x: len(covered(x, question)), default=None
    )
    found = best if best and covered(best, question) else None
    return ScreenPlan(
        in_scope=found is not None, strategy_id=found["id"] if found else "none", also=[],
        params=[],
        extra_conditions=[], limit=5,
        reason="Chosen by keyword, with default settings, because no language model was used.",
    )  # fmt: skip


def build(agents: Agents) -> Any:
    g = StateGraph(State)
    for name in ("guard", "planner", "screener", "portfolio", "analyst", "critic", "composer"):
        g.add_node(name, getattr(agents, name))
    g.add_edge(START, "guard")
    g.add_conditional_edges(
        "guard", lambda s: "composer" if s.get("refusal") else "planner", ["composer", "planner"]
    )
    g.add_conditional_edges(
        "planner", lambda s: "composer" if s.get("refusal") else "screener", ["composer", "screener"]
    )
    g.add_conditional_edges(
        "screener", lambda s: "composer" if s.get("refusal") else "portfolio", ["composer", "portfolio"]
    )
    g.add_edge("portfolio", "analyst")
    g.add_edge("analyst", "critic")
    g.add_conditional_edges(
        "critic",
        lambda s: (
            "composer" if s["review"].approved or s["revisions"] > settings.max_revisions else "analyst"
        ),
        ["composer", "analyst"],
    )
    g.add_edge("composer", END)
    return g.compile()
