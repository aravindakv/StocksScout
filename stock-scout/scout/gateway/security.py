"""Password hashing, session tokens and rate limits."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

import jwt
import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = structlog.get_logger()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26)
    # Colons, not dollar signs: Docker Compose would try to expand a dollar sign in .env.
    return f"scrypt:15:8:1:{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, log_n, r, p, salt, digest = stored.split(":")
        got = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt), n=2 ** int(log_n), r=int(r), p=int(p), maxmem=2**26
        )
        return hmac.compare_digest(got.hex(), digest)
    except ValueError:
        return False


def issue_token(user: str, secret: str, minutes: int) -> str:
    now = datetime.now(UTC)
    claims = {"sub": user, "iat": now, "exp": now + timedelta(minutes=minutes), "aud": "stock-scout"}
    return jwt.encode(claims, secret, algorithm="HS256")


def read_token(token: str, secret: str) -> str | None:
    try:
        # The algorithm is fixed here; it is never taken from the token.
        claims = jwt.decode(
            token, secret, algorithms=["HS256"], audience="stock-scout", options={"require": ["exp", "sub"]}
        )
        return claims["sub"]
    except jwt.InvalidTokenError:
        return None


async def allow(redis: Redis, key: str, limit: int, seconds: int, *, if_down: bool) -> bool:
    """Fixed-window counter in Redis, so that all gateway replicas share one count.
    `if_down` says what happens without Redis: reads continue, logins do not."""
    try:
        name = f"rate:{key}:{seconds}"
        async with redis.pipeline(transaction=True) as p:
            p.incr(name)
            p.expire(name, seconds, nx=True)
            count, _ = await p.execute()
        return int(count) <= limit
    except RedisError:
        log.error("rate_limiter_unavailable", allowed=if_down)
        return if_down
