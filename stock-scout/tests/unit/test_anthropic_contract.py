"""Sends real requests of the Anthropic client library to a local imitation of the Claude API.

It checks what we send and that we can read the reply. How well a model answers is measured by
scripts/evaluate_agents.py.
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
from scout.agents.messages import Analysis, Explanation, Headlines, ScreenPlan
from scout.common.resilience import CircuitBreaker

ANSWERS = {
    ScreenPlan: {"in_scope": True, "strategy_id": "golden_cross", "also": [], "params": [], "extra_conditions": [], "limit": 5, "reason": "ok"},
    Analysis: {"summary": "s", "notes": []},
    Explanation: {"summary": "s", "strongest_for": "f", "strongest_against": "a", "blind_spot": "b", "check_first": ["c", "d"]},
    Headlines: {"notes": [{"id": 0, "kind": "results", "serious": False}]},
}  # fmt: skip


@pytest.fixture
def api(monkeypatch):
    class Api(BaseHTTPRequestHandler):
        requests: list[dict] = []
        status, content = 200, "{}"

        def do_POST(self):
            Api.requests.append(
                json.loads(self.rfile.read(int(self.headers["content-length"]))) | {"path": self.path}
            )
            body = {
                "id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "stop_reason": "end_turn", "stop_sequence": None,
                "content": [{"type": "text", "text": Api.content}], "usage": {"input_tokens": 2000, "output_tokens": 100},
            }  # fmt: skip
            raw = json.dumps(
                body if Api.status == 200 else {"type": "error", "error": {"type": "x", "message": "no"}}
            ).encode()
            self.send_response(Api.status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invented")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(llm_module, "breaker", CircuitBreaker("llm-test", failure_threshold=2))
    llm_module._model.cache_clear()
    yield Api
    llm_module._model.cache_clear()
    server.shutdown()


@pytest.mark.parametrize("schema", list(ANSWERS))
async def test_request_and_reply(api, schema):
    api.content = json.dumps(ANSWERS[schema])
    llm = Llm(FakeAsyncRedis(decode_responses=True))
    got = await llm.ask("planner", "claude-haiku-5-5", "system", "user", schema, mine=False)
    assert got == schema(**ANSWERS[schema])
    sent = api.requests[-1]
    assert sent["path"].startswith("/v1/messages") and sent["model"] == "claude-haiku-5-5"
    assert sent["max_tokens"] == settings.max_output_tokens and sent["output_config"]["effort"] == "low"
    assert sent["output_config"]["format"]["type"] == "json_schema" and not sent.get("tools")
    # 2,000 tokens in at $0.10 and 100 out at $0.50 per million
    assert await llm.spent_today() == pytest.approx(Decimal("0.00025"), abs=Decimal("0.000002"))


async def test_failures_become_a_fallback(api):
    api.status = 400
    with pytest.raises(LlmUnavailable):
        await Llm(FakeAsyncRedis(decode_responses=True)).ask(
            "planner", "claude-haiku-5-5", "s", "u", ScreenPlan, mine=False
        )
