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
