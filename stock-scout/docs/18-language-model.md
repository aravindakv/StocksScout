# 18 Claude subscription, and where the language model works

**Can the system use your Claude subscription? Yes, for you alone.** Your computer runs Claude Code's command `claude -p`, signed in with your own account. According to [Anthropic's help page](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan), such calls count against the usage limits of your plan. No extra bill arises, unless you have switched on paid usage beyond your limits in your Claude settings. Check that switch first.

This was checked on 26 December 2026. Anthropic has announced and withdrawn a change to it before, so read the page again if something stops working.

## 1. Three ways to a model

| `LLM_PROVIDER` | You need | You pay | Who gets answers from it |
|---|---|---|---|
| `stub` | nothing | nothing | Nobody. Fixed rules, keywords and text templates do the work |
| `claude-plan` | Claude Pro, Max, Ultra, Team or Enterprise | nothing extra; it uses up your plan's limits (paid extra usage must be off) | Only you, the first admin |
| `anthropic` | an API key from the [Claude Console](https://platform.claude.com) | per call, guide 14 | Everyone who may ask questions |

`openai` still works too, with its own key.

**The rule behind "only you".** Anthropic's [terms for Claude Code](https://code.claude.com/docs/en/legal-and-compliance) say that plan limits assume ordinary, individual use, and that an app must not send other people's requests through a Free, Pro, Max or Ultra login. So the code checks who asked, before it looks for an answer. Everybody else gets the answer without a model. If you want to share the system, or build a product from it, use an API key.

**With Max, Ultra or Team, look at your API credits.** Those plans include [monthly credits for the Claude API](https://support.claude.com/en/articles/17154008), which you claim once in the billing settings. With them, `anthropic` can cost nothing extra as well. Pro has no such credits.

If the subscription belongs to your employer, ask there first whether private use is allowed.

## 2. Connect your subscription

Install Claude Code on the computer itself, not in Docker, and sign in:

```bash
curl -fsSL https://claude.ai/install.sh | bash      # macOS, Linux, WSL
claude auth login                                   # opens the browser; choose your subscription
```

Then, in the project folder:

```bash
scripts/claude.sh --check
```

```text
Claude Code 2.1.358, signed in with your subscription. At most 150 calls a day.
```

The check makes no call. It refuses if Claude Code would pay with an API key instead of your subscription.

Set `LLM_PROVIDER=claude-plan` in `.env`, then:

```bash
docker compose up -d --wait
scripts/claude.sh                # keep this window open while you use the system
```

**Check:** the **System** button says "Your Claude subscription is connected". Ask *"golden cross in the last 10 sessions"*. The window shows one line per call, with the number of tokens and never the text.

When you close the window, everything goes on without a model. Nothing waits for it.

## 3. How it stays safe

Your Claude login stays outside Docker, like your Kite login. No container can see it:

```text
worker  --question-->  Redis  <--fetches--  scripts/claude.sh  -->  claude -p  -->  Claude
worker  <--reply-----  Redis  <--brings---  scripts/claude.sh  <--
```

- `scripts/claude.sh` opens no port. It asks the gateway for work, with a key of its own (`BRIDGE_KEY`).
- Claude Code starts in an empty folder, without any tool. It cannot read files, run commands or open web pages, whatever a headline tells it.
- It starts without your API keys and your own settings, so nothing is billed by mistake and none of your notes are sent.
- Only the models in `CLAUDE_MODELS` are allowed, and at most `CLAUDE_CALLS_PER_DAY` calls. Both are checked on your computer too, so a broken container cannot use up your plan.
- After a usage limit or a lost login it pauses for 15 minutes, and questions get their answer without a model.

**`scout/claude/plan.py`**

```python
"""Asks Claude through Claude Code's own command, `claude -p`, signed in with your subscription.

Anthropic allows this for your own use. It does not allow an app to answer other people through your
subscription, so the system sends only the questions of its owner here (see scout/agents/llm.py).
"""

import asyncio
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from scout.common.contracts import ClaudeQuestion, ClaudeReply

OLDEST = (2, 1, 259)  # the first version that knows every option below
PAUSE_SECONDS = 900  # after a usage limit or a lost login, instead of asking again and again
# Claude Code starts with nothing else from your environment. Above all not with ANTHROPIC_API_KEY,
# which it would prefer to your subscription, and which would bill you for each call.
PASSED_ON = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
    "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "NODE_EXTRA_CA_CERTS",
)  # fmt: skip


class PlanProblem(Exception):
    """Claude Code is missing, too old, or not signed in with a subscription."""


class ClaudePlan:
    def __init__(
        self,
        binary: str = "claude",
        models: tuple[str, ...] = ("claude-haiku-5-5", "claude-sonnet-5-6"),
        calls_per_day: int = 150,
        more_env: dict[str, str] | None = None,
    ) -> None:
        self.binary, self.models, self.calls_per_day = binary, models, calls_per_day
        self.env = {k: os.environ[k] for k in PASSED_ON if k in os.environ} | {
            "CLAUDE_CODE_MAX_RETRIES": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8000",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        self.env |= more_env or {}
        self.paused_until, self.pause_reason = 0.0, ""
        self.day, self.calls = "", 0

    # ---------- before the first question ----------
    async def check(self) -> str:
        """Returns the version, or raises with what you have to do."""
        try:
            _, out, _ = await self._run(["--version"], seconds=20)
        except FileNotFoundError:
            raise PlanProblem("Claude Code is not installed. See guide 18, part 2.") from None
        found = re.match(r"(\d+)\.(\d+)\.(\d+)", out)
        if not found or tuple(map(int, found.groups())) < OLDEST:
            raise PlanProblem(f"Claude Code is too old ({out.strip()}). Update it with: claude update")
        _, out, _ = await self._run(["auth", "status"], seconds=20)
        try:
            method = json.loads(out).get("authMethod")
        except ValueError:
            method = None
        if method == "none":
            raise PlanProblem("Claude Code is not signed in. Sign in with: claude auth login")
        if method not in ("claude.ai", "oauth_token"):
            raise PlanProblem(
                f"Claude Code uses another way to pay than your subscription ({method}). "
                "Sign in with: claude auth login. An API key in ~/.claude/settings.json must go first."
            )
        return found[0]

    # ---------- one question ----------
    async def ask(self, q: ClaudeQuestion) -> ClaudeReply:
        if q.model not in self.models:
            return ClaudeReply(error="model not allowed on this computer")
        if time.time() < self.paused_until:
            return ClaudeReply(error=self.pause_reason)
        if (today := time.strftime("%Y-%m-%d")) != self.day:
            self.day, self.calls = today, 0
        if self.calls >= self.calls_per_day:
            return ClaudeReply(error="daily number of calls reached")
        self.calls += 1
        with tempfile.TemporaryDirectory(prefix="scout-claude-") as empty:  # no project files in reach
            instructions = Path(empty) / "instructions.txt"
            instructions.write_text(q.system, encoding="utf-8")
            try:
                _, out, _ = await self._run(
                    self.command(q, instructions), q.user, seconds=max(1, q.expires - time.time()), cwd=empty
                )
            except TimeoutError:
                return ClaudeReply(error="Claude did not answer in time")
            except OSError:
                return ClaudeReply(error="Claude Code could not be started")
        return self._read(out)

    @staticmethod
    def command(q: ClaudeQuestion, instructions: Path) -> list[str]:
        """Text in, one JSON object out. Without tools, Claude can neither read your files, nor run a
        command, nor open a web page, whatever a headline or a question tells it to do."""
        return [
            "-p", "--model", q.model, "--effort", q.effort,
            "--system-prompt-file", str(instructions),
            "--output-format", "json", "--json-schema", json.dumps(q.json_schema),
            "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",  # no tools of any kind
            "--setting-sources", "", "--disable-slash-commands",  # nothing from your own setup
            "--permission-prompts", "none", "--no-session-persistence",  # nobody answers, nothing is kept
        ]  # fmt: skip

    def _read(self, out: str) -> ClaudeReply:
        try:
            r: dict[str, Any] = json.loads(out)
            used = r.get("usage") or {}
            tokens_in = sum(
                int(used.get(k) or 0)
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            reply = ClaudeReply(input_tokens=tokens_in, output_tokens=int(used.get("output_tokens") or 0))
        except (ValueError, TypeError, AttributeError):
            return ClaudeReply(error="Claude Code gave no readable reply")
        if r.get("is_error"):
            # Only what kind of error: the full text can repeat parts of the question.
            status = r.get("api_error_status")
            if status == 429 or re.search(
                r"(usage|session|weekly|rate) limit|hit your", str(r.get("result")), re.I
            ):
                self._pause("the usage limit of the subscription is reached")
                return ClaudeReply(error=self.pause_reason)
            if status in (401, 403) or r.get("api_error") == "no_credential":
                self._pause("Claude Code is not signed in")
                return ClaudeReply(error=self.pause_reason)
            return reply.model_copy(update={"error": f"Claude reported an error ({status or 'unknown'})"})
        if not isinstance(r.get("structured_output"), dict):
            return reply.model_copy(update={"error": "Claude gave no answer in the agreed form"})
        return reply.model_copy(update={"output": r["structured_output"]})

    def _pause(self, reason: str) -> None:
        self.paused_until, self.pause_reason = time.time() + PAUSE_SECONDS, reason

    async def _run(
        self, arguments: list[str], text: str = "", *, seconds: float, cwd: str | None = None
    ) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            self.binary, *arguments, env=self.env, cwd=cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            async with asyncio.timeout(seconds):
                out, err = await process.communicate(text.encode())
        except BaseException:  # too late, or the program is being stopped: leave nothing running
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        return process.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
```


**`scout/claude/app.py`**

```python
"""Brings the agents' questions to Claude, and the replies back. It runs on your computer, outside
Docker, because your Claude login is there.

  scripts/claude.sh            keep it running while you use the system
  scripts/claude.sh --check    only check Claude Code and the login; no call is made

It opens no port. It asks the gateway for work, so nothing can reach it from outside.
"""

import asyncio
import signal
import sys
import time
from typing import Any

import httpx
from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from scout.claude.plan import ClaudePlan, PlanProblem
from scout.common.contracts import ClaudeQuestion, ClaudeReply

AT_ONCE = 2  # calls side by side


class BridgeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    port: int = 8080  # of the system in Docker
    bridge_key: str = Field(min_length=24)
    claude_bin: str = "claude"
    claude_models: str = "claude-haiku-5-5,claude-sonnet-5-6"  # nothing else may be asked for
    claude_calls_per_day: int = 150


class WrongKey(Exception):
    pass


async def one_round(http: httpx.AsyncClient, plan: Any) -> str | None:
    """Fetches one question and answers it. Returns a line for the terminal, or None if there was none."""
    r = await http.post("/api/claude/next")
    if r.status_code == 401:
        raise WrongKey
    r.raise_for_status()
    if not (body := r.json()["question"]):
        return None
    try:
        q = ClaudeQuestion.model_validate(body)
    except ValidationError:
        return "a question that cannot be read was ignored"
    start = time.monotonic()
    reply: ClaudeReply = await plan.ask(q)
    (await http.post(f"/api/claude/replies/{q.id}", json=reply.model_dump())).raise_for_status()
    result = reply.error or f"{reply.input_tokens} tokens in, {reply.output_tokens} out"
    return f"{q.agent}, {q.model}: {result}, {time.monotonic() - start:.1f} s"  # never the text itself


async def keep_going(http: httpx.AsyncClient, plan: Any) -> None:
    there = True
    while True:
        try:
            line = await one_round(http, plan)
            if not there:
                print("The system answers again.", flush=True)
            there = True
            if line:
                print(f"{time.strftime('%H:%M:%S')}  {line}", flush=True)
        except (httpx.HTTPError, KeyError, ValueError):
            if there:
                print("The system does not answer. Is it running? Trying again every 5 seconds.", flush=True)
            there = False
            await asyncio.sleep(5)


async def main(only_check: bool) -> int:
    s = BridgeSettings()  # type: ignore[call-arg]
    models = tuple(m.strip() for m in s.claude_models.split(",") if m.strip())
    plan = ClaudePlan(s.claude_bin, models, s.claude_calls_per_day)
    try:
        version = await plan.check()
    except PlanProblem as exc:
        print(exc)
        return 1
    print(
        f"Claude Code {version}, signed in with your subscription. At most {s.claude_calls_per_day} calls a day."
    )
    if only_check:
        return 0
    headers = {"authorization": f"Bearer {s.bridge_key}"}
    base = f"http://localhost:{s.port}"
    print("Waiting for questions. Stop with Ctrl+C.", flush=True)
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=60, trust_env=False) as http:
        tasks = [asyncio.create_task(keep_going(http, plan)) for _ in range(AT_ONCE)]
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, lambda: [t.cancel() for t in tasks])
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            print("\nStopped.")
        except WrongKey:
            for t in tasks:
                t.cancel()
            print("The system does not accept the key. BRIDGE_KEY in .env has changed since it was started.")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--check" in sys.argv[1:])))
```


**`scripts/claude.sh`**

```bash
#!/usr/bin/env bash
# Lets the agents use your Claude subscription. Sign in first: claude auth login
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m scout.claude.app "$@"
```


**`scout/agents/bridge.py`**

```python
"""How a question for Claude leaves Docker, and how the answer comes back.

Your Claude login stays on your computer, like your Kite login. So no container calls Claude.
The worker leaves its question here, in Redis. The program behind scripts/claude.sh, outside Docker,
fetches it through the gateway, asks Claude with your subscription, and brings back the reply:

  worker --question--> Redis <--fetches-- scripts/claude.sh --> claude -p
  worker <--reply----- Redis <--brings--- scripts/claude.sh <--
"""

import json
import time
import uuid
from typing import Any

from redis.asyncio import Redis

from scout.common.contracts import ClaudeQuestion, ClaudeReply

WAITING, PRESENT = "claude:waiting", "claude:present"
PRESENT_SECONDS = 90  # longer than one call takes, because the program does not ask for work meanwhile


class NoReply(Exception):
    """Nobody answered, or the answer was an error. The message says why, in a few words."""


async def connected(r: Redis) -> bool:
    return bool(await r.exists(PRESENT))


# ---------- the worker's side ----------
async def ask(r: Redis, seconds: float, **content: Any) -> ClaudeReply:
    if not await connected(r):
        raise NoReply("scripts/claude.sh is not running")
    q = ClaudeQuestion(id=str(uuid.uuid4()), expires=time.time() + seconds, **content)
    await r.set(f"claude:asked:{q.id}", 1, ex=int(seconds) + 5)
    await r.rpush(WAITING, q.model_dump_json(by_alias=True))
    while (left := q.expires - time.time()) > 0:
        # Short waits, because the connection gives up on a silent server.
        if found := await r.blpop([f"claude:reply:{q.id}"], timeout=min(5, max(1, int(left)))):
            reply = ClaudeReply.model_validate_json(found[1])
            if reply.error:
                raise NoReply(reply.error)
            return reply
    raise NoReply("Claude did not answer in time")


# ---------- the side of the program outside Docker ----------
async def next_question(r: Redis, wait: float = 20) -> dict[str, Any] | None:
    """The oldest question that is still worth answering. Waits for one, so that the program need not
    ask every second. Asking is also the sign that the program is there."""
    until = time.monotonic() + wait
    while True:
        await r.set(PRESENT, 1, ex=PRESENT_SECONDS)
        found = await r.blpop([WAITING], timeout=2)
        if found and (q := json.loads(found[1]))["expires"] > time.time() + 1:
            return q
        if not found and time.monotonic() >= until:
            return None


async def bring_back(r: Redis, question_id: str, reply: ClaudeReply) -> bool:
    """Accepts one reply for each question that was really asked."""
    if not await r.delete(f"claude:asked:{question_id}"):
        return False
    async with r.pipeline(transaction=True) as p:
        p.rpush(f"claude:reply:{question_id}", reply.model_dump_json())
        p.expire(f"claude:reply:{question_id}", 60)
        await p.execute()
    return True
```


**Privacy.** On Pro, Max and Ultra, Anthropic may train on your data if you allow it, and that [includes Claude Code](https://code.claude.com/docs/en/data-usage). Look at the switch in your [privacy settings](https://claude.ai/settings/data-privacy-controls) before you start.

## 4. Where a model works, and where it does not

A model is good at reading and wording. It is bad at arithmetic and at being the same twice. That decides the work:

| Task | Who does it | Why |
|---|---|---|
| Understand a question | Plain code if every word is clear, else the small model | "Below 30%" and "but not…" need reading |
| Read headlines | Word list **and** small model | The list misses "Unit II shut after a fire" |
| Explain a screen | Large model, every number checked | Wording |
| Explain a suggestion | Large model, every number checked | Weighing facts that contradict each other |
| Fields, screens, backtests, scores | Plain code | Must be exact and repeatable |
| "Consider buying", "Consider selling" | Fixed rules in `advice.yaml` | You can check and test them |
| Shares, prices, stop-losses, orders | Plain code, and your typed confirmation | Money |

**Headlines** are read once each, 40 in one call, when no question is waiting. The model chooses a kind from a list and says whether a careful owner should read it first. Its verdict can hold back "Consider buying". It can never cause it, never add a point, and never remove a warning of the word list. A manipulated headline therefore gains nothing.

**`scout/agents/headlines.py`**

```python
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
```


**"Explain in plain words"** stands below every suggestion. The model gets the rules' reasons, the figures with their meaning, and the headlines. It writes what speaks most for and against the stock, what the rules may misjudge for this kind of company, and what to look up first. It may not change the label. A text with a number that is not in the facts, or with "you should buy", goes back once and is then dropped. How many shares you hold, what you paid and what they are worth are never sent.

**`scout/agents/explain.py`**

```python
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
```


## 5. How calls are saved

| Measure | Effect |
|---|---|
| Clear questions skip the model | "Golden cross" needs no call for the plan |
| Memory | The same question about the same data is asked once. A plan is kept for 30 days, a text until the data changes, 3 days at most |
| Headlines in groups of 40 | The instructions are sent once instead of 40 times |
| Small model for reading, large one for writing | On the API, the small one costs a twentieth |
| Only the figures that matter | The data for the analyst became about a quarter shorter |
| Little thinking for simple work | `EFFORT` in `llm.py` |

The **System** page counts questions that needed no model, and answers from memory.

## 6. Measure it before you trust it

```bash
.venv/bin/python scripts/evaluate_agents.py                              # plain code
LLM_PROVIDER=claude-plan .venv/bin/python scripts/evaluate_agents.py     # your subscription, about 16 calls
```

It asks 19 questions and shows 20 invented headlines, chosen to be difficult. Plain code gets 13 questions and 8 headlines right. **How many Claude gets right is not known yet**, because these guides were written without access to an account. Expect at least 18 and 18. If it gets fewer, look at the misses before you rely on it.

## 7. If something does not work

| You see | Do this |
|---|---|
| "scripts/claude.sh is not running" in an answer | Start it, or set `LLM_PROVIDER=stub` |
| "Claude Code uses another way to pay than your subscription" | `claude auth login`. If it stays, remove the API key from `~/.claude/settings.json` |
| "the usage limit of the subscription is reached" | Wait for the time shown under Usage in your Claude settings. Your chats with Claude use the same limits |
| "the Claude subscription answers only its owner" | Somebody else asked. That is on purpose |
| "The system does not accept the key" | `.env` changed. Run `docker compose up -d`, then start the script again |
| `run scripts/make_env.py first` after an update from an earlier version | Add `BRIDGE_KEY=` with the output of `openssl rand -hex 32` to `.env`, and leave `PLANNER_MODEL` and `ANALYST_MODEL` empty |
| "model not allowed on this computer" | Add the model to `CLAUDE_MODELS` in `.env` |

## Checkpoint

**`tests/unit/test_claude_bridge.py`**

```python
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
```


**`tests/unit/test_headlines.py`**

```python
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
```


**`tests/unit/test_explain.py`**

```python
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
```


**`tests/unit/test_anthropic_contract.py`**

```python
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
```


**`tests/contract/test_claude_code.py`**

```python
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
```


```bash
.venv/bin/python -m pytest -q tests/unit/test_claude_bridge.py tests/unit/test_headlines.py tests/unit/test_explain.py tests/unit/test_anthropic_contract.py
CLAUDE_BIN=$(which claude) .venv/bin/python -m pytest -q tests/contract/test_claude_code.py
```

The second command runs your real Claude Code against an imitation of the Claude API on your own computer. No question leaves it, and nothing counts against your plan. Repeat it after an update of Claude Code.
