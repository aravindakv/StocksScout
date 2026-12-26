"""Reading headlines with a scripted model."""

import json

import pytest
from fakeredis import FakeAsyncRedis

from scout.agents import headlines
from scout.agents.config import settings
from scout.agents.llm import LlmUnavailable
from scout.agents.messages import HeadlineNote, Headlines
from tests.unit.test_advice import GOOD, one


class Market:
    def __init__(self, *titles):
        self.waiting, self.labels = [{"id": 100 + i, "title": t} for i, t in enumerate(titles)], []

    async def request(self, method, _, *, params=None, json=None):
        if method == "GET":
            done = {x["id"] for x in self.labels}
            return [n for n in self.waiting if n["id"] not in done][: params["limit"]]
        self.labels += json
        return {"stored": len(json)}


class Reader:
    enabled = True

    def __init__(self, reply):
        self.reply, self.sent = reply, []

    async def ask(self, _a, _m, system, user, schema, *, mine, keep_days=0):
        self.sent.append(json.loads(user))
        if isinstance(self.reply, Exception):
            raise self.reply
        return Headlines(notes=self.reply)


@pytest.fixture
def redis(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    return FakeAsyncRedis(decode_responses=True)


async def test_each_title_is_asked_once_and_every_row_gets_its_label(redis):
    market = Market("Unit II shut after fire", "Results out", "Results out")
    llm = Reader(
        [
            HeadlineNote(id=0, kind="operations stopped", serious=True),
            HeadlineNote(id=1, kind="results", serious=False),
        ]
    )
    assert await headlines.read_some(llm, market, redis) == 3
    assert [x["title"] for x in llm.sent[0]] == ["Unit II shut after fire", "Results out"]
    assert [(x["id"], x["serious"]) for x in market.labels] == [(100, True), (101, False), (102, False)]
    assert await headlines.read_some(llm, market, redis) == 0 and len(llm.sent) == 1


async def test_invented_ids_are_ignored_and_forgotten_ones_are_not_asked_for_ever(redis):
    market = Market("A headline")
    llm = Reader([HeadlineNote(id=77, kind="other", serious=True)])
    await headlines.read_some(llm, market, redis)
    assert market.labels == [{"id": 100, "kind": "other", "serious": False}]


async def test_a_failure_waits_before_it_tries_again(redis):
    market, llm = Market("A headline"), Reader(LlmUnavailable("circuit open"))
    assert await headlines.read_some(llm, market, redis) == 0
    assert await headlines.read_some(llm, market, redis) == 0
    assert len(llm.sent) == 1 and market.labels == []


async def test_nothing_happens_while_the_subscription_is_not_connected(redis, monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "claude-plan")
    llm = Reader([])
    assert await headlines.read_some(llm, Market("A headline"), redis) == 0 and llm.sent == []


# ---------- what a verdict can do to a suggestion ----------
def judged(title, **label):
    news = [
        {
            "symbol": "X",
            "title": title,
            "url": "https://x.example/1",
            "source": "s",
            "published": "2026-01-01",
            **label,
        }
    ]
    return one(GOOD, news=news)


def test_a_verdict_can_only_add_a_warning():
    plain = judged("Wins large contract")
    praised = judged("Wins large contract", kind="order or contract", serious=False)
    assert (
        praised["score"] == plain["score"] and praised["suggestion"] == plain["suggestion"]
    )  # no points for praise
    warned = judged("Unit II shut after fire", kind="operations stopped", serious=True)
    assert warned["news"][0]["flag"] and "Unit II shut" in warned["against"][-1]
    assert warned["score"] == plain["score"] and warned["suggestion"] != "Consider buying"


def test_a_verdict_cannot_take_the_warning_of_the_word_list_away():
    assert judged("Auditor resigns with immediate effect", kind="routine notice", serious=False)["news"][0][
        "flag"
    ]
