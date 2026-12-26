"""Explains one suggestion in plain words: rules -> explainer <-> critic -> composer.

The rules have decided already. The language model gets their facts and may weigh and explain them. It
cannot change the label or the score, and a text with a number that is not in the facts is rejected.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

from scout.agents import prompts
from scout.agents.config import settings
from scout.agents.graph import TEXT_KEPT_DAYS, message
from scout.agents.guardrails import is_supported, numbers_in, wording
from scout.agents.llm import Llm, LlmUnavailable
from scout.agents.messages import Explanation, Message, Review
from scout.common.resilience import ResilientClient

Emit = Callable[[list[Message]], Awaitable[None]]
NOTE = (
    "Fixed rules made the suggestion. The language model only explains it, and every number was compared with "
    "the data. Its opinion can still be wrong. The decision is yours."
)


def facts_of(row: dict[str, Any], meanings: dict[str, str]) -> dict[str, Any]:
    """What the model may know. How many shares you hold, what you paid and what they are worth stay here."""
    return {
        "stock": row["symbol"], "company": row["name"], "label": row["suggestion"], "score": row["score"],
        "already_held": row["held"] is not None,
        "reasons_for": row["for"], "reasons_against": [r for r in row["against"] if r not in row["private"]],
        "not_judged_for_lack_of_figures": row["not_known"],
        "figures": {k: {"value": v, "meaning": meanings.get(k, k)} for k, v in row["figures"].items()},
        "headlines": [{"date": n["published"][:10], "title": n["title"], "kind": n["kind"]} for n in row["news"]],
    }  # fmt: skip


def check(e: Explanation, facts: dict[str, Any]) -> list[str]:
    problems = []
    texts = [e.summary, e.strongest_for, e.strongest_against, e.blind_spot, *e.check_first]
    if any(len(t) > 600 for t in texts) or not 2 <= len(e.check_first) <= 5:
        problems.append("the text is too long, or check_first does not have two to five entries")
    known = [facts["score"], *(f["value"] for f in facts["figures"].values())]
    for text in [*facts["reasons_for"], *facts["reasons_against"], *(f["meaning"] for f in facts["figures"].values()),
                 *(h["title"] for h in facts["headlines"]), *(h["date"] for h in facts["headlines"])]:  # fmt: skip
        known += numbers_in(text)
    for text in texts:
        problems += [f"{n:g} is not in the facts" for n in numbers_in(text) if not is_supported(n, known)]
    if found := wording(" ".join(texts)):
        problems.append(f"wording not allowed: '{found}'")
    return problems


async def explain(
    llm: Llm, screener: ResilientClient, symbol: str, *, is_owner: bool, emit: Emit
) -> dict[str, Any]:
    body = await screener.request(
        "POST", "/v1/advice", json={"scope": "symbols", "symbols": [symbol]}, idempotent=True
    )
    if not body["rows"]:
        return {"status": "refused", "reason": f"There are no figures for {symbol}."}
    row = body["rows"][0]
    facts = facts_of(row, await screener.request("GET", "/v1/fields"))
    await emit(message("screener", "explainer", "facts", facts)["messages"])
    base = json.dumps(facts, separators=(",", ":"), ensure_ascii=False)
    answer: dict[str, Any] = {
        "status": "done", "symbol": symbol, "suggestion": row["suggestion"], "as_of": body["as_of"], "text": None,
        "fallbacks": [], "disclaimer": NOTE,
    }  # fmt: skip
    user = base
    for _ in range(2):  # one draft and one correction
        try:
            draft = await llm.ask(
                "explainer", settings.analyst_model, prompts.EXPLAINER, user, Explanation,
                mine=is_owner, keep_days=TEXT_KEPT_DAYS,
            )  # fmt: skip
        except LlmUnavailable as exc:
            return answer | {"fallbacks": [f"explainer: {exc}"]}
        problems = check(draft, facts)
        review = Review(approved=not problems, problems=problems[:12])
        await emit(message("explainer", "critic", "explanation", draft)["messages"])
        await emit(message("critic", "explainer" if problems else "composer", "review", review)["messages"])
        if not problems:
            return answer | {"text": draft.model_dump()}
        user = base + "\n\nYour previous draft was rejected. Fix these problems:\n- " + "\n- ".join(problems)
    return answer | {"fallbacks": ["explainer: text did not pass the checks"]}
