"""Postgres connection pool. Each service connects with its own role and sees its own schema."""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

type Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]


def make_pool(url: str, *, max_size: int = 8) -> Pool:
    return AsyncConnectionPool(
        url,
        min_size=1,
        max_size=max_size,
        timeout=5,
        open=False,
        kwargs={"row_factory": dict_row, "options": "-c statement_timeout=15000"},
        check=AsyncConnectionPool.check_connection,
    )


async def ping(pool: Pool) -> None:
    async with pool.connection(timeout=2) as conn:
        await conn.execute("select 1")
