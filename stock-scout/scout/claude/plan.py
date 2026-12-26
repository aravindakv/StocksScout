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
