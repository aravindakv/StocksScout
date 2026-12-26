"""Users against a real Postgres."""

import asyncio

import psycopg
import pytest

from scout.common.db import make_pool
from scout.gateway import users as users_module
from scout.gateway.users import Users

pytestmark = pytest.mark.integration


async def test_first_admin_and_quick_lockout(url, monkeypatch):
    async with make_pool(url("gateway")) as pool:
        users = Users(pool)
        await asyncio.gather(*(users.ensure_first_admin("owner", "hash") for _ in range(4)))
        await users.ensure_first_admin("intruder", "hash")  # somebody exists already
        assert (await users.get("owner")).role == "admin" and await users.get("intruder") is None
        with psycopg.connect(url("gateway")) as c:
            c.execute("update users set disabled = true where username = 'owner'")
        assert await users.get("owner")  # from the cache, for at most 30 seconds
        monkeypatch.setattr(users_module, "CACHE_SECONDS", 0)
        assert await users.get("owner") is None
