"""Runs the real `claude` command against a local imitation of the Claude API, with an invented login.

  CLAUDE_BIN=$(which claude) pytest tests/contract/test_claude_code.py

No question leaves your computer and nothing counts against your subscription. It checks what an update of
Claude Code could change: the options, the form of the reply, and that nothing of your setup is sent along.
"""

import json
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scout.agents.messages import Explanation, Headlines, ScreenPlan
from scout.claude.plan import ClaudePlan, PlanProblem
from scout.common.contracts import ClaudeQuestion

BINARY = os.environ.get("CLAUDE_BIN", "")
pytestmark = pytest.mark.skipif(
    not BINARY or not shutil.which(BINARY), reason="set CLAUDE_BIN to the claude command"
)
ANSWER = {"notes": [{"id": 0, "kind": "results", "serious": False}]}


class Api(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict] = []
    status, answer, wait = 200, ANSWER, 0.0

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        Api.seen.append(
            body | {"login": self.headers.get("authorization"), "key": self.headers.get("x-api-key")}
        )
        time.sleep(Api.wait)
        if Api.status != 200:
            return self.send(
                "application/json",
                json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "no"}}),
            )
        used = {"input_tokens": 120, "cache_read_input_tokens": 80, "output_tokens": 1}
        start = {
            "id": "m",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": used,
        }
        block = {"type": "tool_use", "id": "t1", "name": "StructuredOutput", "input": {}}
        events = [
            ("message_start", {"message": start}),
            ("content_block_start", {"index": 0, "content_block": block}),
            (
                "content_block_delta",
                {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(Api.answer)}},
            ),
            ("content_block_stop", {"index": 0}),
            (
                "message_delta",
                {"delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 40}},
            ),
            ("message_stop", {}),
        ]
        self.send(
            "text/event-stream",
            "".join(f"event: {n}\ndata: {json.dumps({'type': n} | p)}\n\n" for n, p in events),
        )

    def send(self, kind, text):
        self.send_response(Api.status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *_):
        pass


@pytest.fixture
def plan(tmp_path, monkeypatch):
    Api.seen, Api.status, Api.answer, Api.wait = [], 200, ANSWER, 0.0
    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    # Your own setup, which must not reach the agents.
    (home / ".claude/CLAUDE.md").write_text("PRIVATE-NOTES")
    (home / ".claude/settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-from-settings"}})
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "invented-login")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-would-be-billed")
    more = {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
    }
    yield ClaudePlan(BINARY, more_env=more)
    server.shutdown()


def question(schema=Headlines, seconds=30.0, model="claude-haiku-5-5"):
    return ClaudeQuestion(id="1" * 36, expires=time.time() + seconds, agent="headlines", model=model, effort="low",
                          system="SORT THEM", user="[titles] ₹", schema=schema.model_json_schema())  # fmt: skip


async def test_version_and_login(plan, tmp_path):
    with pytest.raises(PlanProblem, match="settings.json"):  # a key there would be billed for each call
        await plan.check()
    (tmp_path / "home/.claude/settings.json").unlink()
    assert (await plan.check()).startswith("2.")
    plan.env.pop("CLAUDE_CODE_OAUTH_TOKEN")
    with pytest.raises(PlanProblem, match="claude auth login"):
        await plan.check()
    plan.binary = "claude-that-does-not-exist"
    with pytest.raises(PlanProblem, match="not installed"):
        await plan.check()


async def test_question_and_reply(plan):
    r = await plan.ask(question())
    assert (r.output, r.error, r.input_tokens, r.output_tokens) == (ANSWER, "", 200, 40)
    sent = Api.seen[0]
    assert (
        sent["login"] == "Bearer invented-login" and sent["key"] is None
    )  # the subscription, not a billed key
    assert sent["model"] == "claude-haiku-5-5" and sent["output_config"]["effort"] == "low"
    assert "SORT THEM" in json.dumps(sent["system"]) and "[titles] ₹" in json.dumps(
        sent["messages"], ensure_ascii=False
    )
    assert "PRIVATE-NOTES" not in json.dumps(sent)
    usable = {t["name"] for t in sent["tools"]} - {"StructuredOutput", "DeferredToolPlaceholder"}
    assert usable == set()  # no shell, no files, no web


@pytest.mark.parametrize("schema", [ScreenPlan, Explanation, Headlines])
async def test_our_schemas_are_accepted(plan, schema):
    await plan.ask(question(schema))
    assert Api.seen, "Claude Code refused the schema before it asked"


async def test_an_answer_of_the_wrong_form_is_an_error(plan):
    Api.answer = {"notes": "none"}
    assert (await plan.ask(question(seconds=20))).error


async def test_a_usage_limit_stops_further_questions_for_a_while(plan):
    Api.status = 429
    first = await plan.ask(question())
    asked = len(Api.seen)
    second = await plan.ask(question())
    assert "usage limit" in first.error and second.error == first.error and len(Api.seen) == asked


async def test_a_slow_answer_is_given_up(plan):
    Api.wait = 10
    start = time.monotonic()
    assert "in time" in (await plan.ask(question(seconds=3))).error and time.monotonic() - start < 6


async def test_limits_of_this_computer(plan):
    assert "not allowed" in (await plan.ask(question(model="claude-fable-5-2"))).error
    plan.calls_per_day = 1
    await plan.ask(question())
    assert "daily number" in (await plan.ask(question())).error
    assert len(Api.seen) == 1
