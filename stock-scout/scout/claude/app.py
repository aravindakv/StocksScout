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
