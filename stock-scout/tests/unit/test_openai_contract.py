"""Sends real requests of the OpenAI client library to a local imitation of the API.

It checks what we send (model, limits, strict schema) and that we can read the reply. It cannot
check how well a model answers; for that, see scripts/evaluate_agents.py.
"""

import json
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fakeredis import FakeAsyncRedis

from scout.agents import llm as llm_module
from scout.agents.config import settings
from scout.agents.llm import Llm, LlmUnavailable
from scout.agents.messages import Analysis, ScreenPlan
from scout.common.resilience import CircuitBreaker

PLAN = {
    "in_scope": True, "strategy_id": "golden_cross", "also": [], "params": [{"name": "within_sessions", "value": 10}], "limit": 5,
    "extra_conditions": [{"field": "rsi14", "op": "<", "value": 60, "other": None, "low": None, "high": None}],
    "reason": "ok",
}  # fmt: skip


@pytest.fixture
def api(monkeypatch):
    class Api(BaseHTTPRequestHandler):
        requests: list[dict] = []
        status, content = 200, json.dumps(PLAN)

        def do_POST(self):
            Api.requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            body = {
                "id": "x", "object": "chat.completion", "created": 1, "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": Api.content}}],
                "usage": {"prompt_tokens": 2000, "completion_tokens": 100, "total_tokens": 2100},
            }  # fmt: skip
            raw = json.dumps(body if Api.status == 200 else {"error": {"message": "no"}}).encode()
            self.send_response(Api.status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "invented")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(llm_module, "breaker", CircuitBreaker("llm-test", failure_threshold=2))
    llm_module._model.cache_clear()
    yield Api
    llm_module._model.cache_clear()
    server.shutdown()


async def test_request_and_reply(api):
    llm = Llm(FakeAsyncRedis(decode_responses=True))
    plan = await llm.ask("planner", "gpt-6-luna", "system", "user", ScreenPlan, mine=False)
    assert plan.strategy_id == "golden_cross" and plan.extra_conditions[0].value == 60
    sent = api.requests[0]
    assert sent["model"] == "gpt-6-luna" and sent["max_completion_tokens"] == settings.max_output_tokens
    assert sent["response_format"]["json_schema"]["strict"] is True
    assert await llm.spent_today() == pytest.approx(Decimal("0.00025"), abs=Decimal("0.000002"))


@pytest.mark.parametrize("schema", [ScreenPlan, Analysis])
async def test_schema_stays_within_strict_mode(api, schema):
    api.content = json.dumps(PLAN if schema is ScreenPlan else {"summary": "s", "notes": []})
    await Llm(FakeAsyncRedis(decode_responses=True)).ask(
        "planner", "gpt-6-luna", "s", "u", schema, mine=False
    )
    sent = api.requests[0]["response_format"]["json_schema"]["schema"]

    def walk(node):
        if isinstance(node, dict):
            assert not {"default", "maxLength", "minLength"} & node.keys(), node
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(sent)


async def test_failures_open_the_circuit(api):
    api.status = 400
    llm = Llm(FakeAsyncRedis(decode_responses=True))
    for _ in range(2):
        with pytest.raises(LlmUnavailable):
            await llm.ask("planner", "gpt-6-luna", "s", "u", ScreenPlan, mine=False)
    sent = len(api.requests)
    with pytest.raises(LlmUnavailable, match="circuit open"):
        await llm.ask("planner", "gpt-6-luna", "s", "u", ScreenPlan, mine=False)
    assert len(api.requests) == sent
