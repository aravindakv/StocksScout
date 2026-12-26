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
