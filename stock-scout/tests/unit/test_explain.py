"""Explaining a suggestion with a scripted model."""

import json

import pytest

from scout.agents.explain import check, explain, facts_of
from scout.agents.llm import LlmUnavailable
from scout.agents.messages import Explanation

ROW = {
    "symbol": "DEMO01", "name": "Demo One", "suggestion": "Wait", "score": 24, "held": {"quantity": 77777, "average_price": 4242.42},
    "for": ["The price is above a rising 200-day average"], "against": ["Little is traded", "It makes up 63% of your holdings already"],
    "private": ["It makes up 63% of your holdings already"], "not_known": ["Debt"],
    "figures": {"mom_12_1": 18.37, "volatility_63d": 41.2},
    "news": [{"title": "Wins order worth Rs 950 crore", "kind": "order or contract", "published": "2026-12-20T10:00:00Z"}],
}  # fmt: skip
GOOD = Explanation(
    summary="It rose by 18.4% over the year but swings widely.", strongest_for="The rise of 18.37%.",
    strongest_against="Volatility of 41%.", blind_spot="The rules cannot see how steady its orders are.",
    check_first=["The order worth Rs 950 crore: over how many years?", "The missing figures on debt."],
)  # fmt: skip


class Screener:
    def __init__(self, rows=(ROW,)):
        self.rows = rows

    async def request(self, _, path, **__):
        return (
            {"mom_12_1": "Return"}
            if path == "/v1/fields"
            else {"rows": list(self.rows), "as_of": "2026-12-24"}
        )


class Model:
    def __init__(self, *replies):
        self.replies, self.sent, self.mine = list(replies), [], None

    async def ask(self, _a, _m, _s, user, _schema, *, mine, keep_days=0):
        self.sent.append(user)
        self.mine = mine
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


async def run(model, screener=None):
    trail = []

    async def emit(new):
        trail.extend(new)

    return await explain(model, screener or Screener(), "DEMO01", is_owner=True, emit=emit), trail


async def test_normal_run_leaves_a_trail():
    model = Model(GOOD)
    a, trail = await run(model)
    assert (
        a["text"]["strongest_against"] == "Volatility of 41%."
        and a["suggestion"] == "Wait"
        and a["fallbacks"] == []
    )
    assert [(m.sender, m.recipient) for m in trail] == [
        ("screener", "explainer"),
        ("explainer", "critic"),
        ("critic", "composer"),
    ]
    assert model.mine is True


async def test_your_holdings_never_leave():
    model = Model(GOOD)
    _, trail = await run(model)
    everything = model.sent[0] + "".join(m.model_dump_json() for m in trail)
    assert not any(secret in everything for secret in ("77777", "4242", "63%"))
    assert json.loads(model.sent[0])["already_held"] is True


async def test_an_invented_number_is_sent_back():
    model = Model(GOOD.model_copy(update={"summary": "Profit grew by 777%."}), GOOD)
    a, trail = await run(model)
    assert "777 is not in the facts" in model.sent[1] and a["text"]["summary"] == GOOD.summary
    assert "777" not in json.dumps(a)


async def test_two_bad_drafts_mean_no_text():
    bad = GOOD.model_copy(update={"summary": "Profit grew by 777%."})
    a, _ = await run(Model(bad, bad))
    assert a["text"] is None and a["suggestion"] == "Wait" and "checks" in a["fallbacks"][0]


async def test_without_a_model_the_reasons_of_the_rules_remain():
    a, _ = await run(Model(LlmUnavailable("the usage limit of the subscription is reached")))
    assert a["status"] == "done" and a["text"] is None and "usage limit" in a["fallbacks"][0]
    a, _ = await run(Model(), Screener(rows=()))
    assert a["status"] == "refused"


@pytest.mark.parametrize(
    "words", ["You should buy it.", "This is a guaranteed winner.", "We recommend it.", "Buy now."]
)
def test_instructions_to_trade_are_rejected(words):
    facts = facts_of(ROW, {})
    assert check(GOOD, facts) == []
    assert "wording" in check(GOOD.model_copy(update={"blind_spot": words}), facts)[0]
