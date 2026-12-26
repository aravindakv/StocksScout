"""SQL for what has no history: the latest price, company accounts, headlines."""

import json
from typing import Any

from scout.common.contracts import Accounts, HeadlineLabel, NewsItem, Quote
from scout.common.db import Pool

KEEP_NEWS_DAYS = 90


async def put_quotes(pool: Pool, items: list[Quote]) -> int:
    """Stores each price unless a newer one is there. Prices of unknown stocks are ignored."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into quotes (symbol, price, previous_close, open, at)
               select %s, %s, %s, %s, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol) do update set price = excluded.price, open = excluded.open,
                 previous_close = excluded.previous_close, at = excluded.at
               where quotes.at <= excluded.at""",
            [(q.symbol, q.price, q.previous_close, q.open, q.at, q.symbol) for q in items],
        )
        return max(cur.rowcount, 0)


async def quotes(pool: Pool) -> list[dict[str, Any]]:
    """Only prices of the last ten minutes. An older one is not a live price any more."""
    async with pool.connection() as conn:
        cur = await conn.execute("select * from quotes where at > now() - interval '10 minutes'")
        return await cur.fetchall()


async def put_accounts(pool: Pool, items: list[Accounts]) -> int:
    """Figures from a second file are added to those from the first; the same figure is replaced."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into accounts (symbol, data, source)
               select %s, %s::jsonb, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol) do update set data = accounts.data || excluded.data,
                 source = excluded.source, imported_at = now()""",
            [(a.symbol, json.dumps(a.data), a.source, a.symbol) for a in items],
        )
        return max(cur.rowcount, 0)


async def accounts(pool: Pool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cur = await conn.execute("select symbol, data, source, imported_at::date as imported from accounts")
        return await cur.fetchall()


async def put_news(pool: Pool, items: list[NewsItem]) -> int:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            """insert into news (symbol, title, url, source, published)
               select %s, %s, %s, %s, %s where exists (select 1 from instruments where symbol = %s)
               on conflict (symbol, url, title) do nothing""",
            [(n.symbol, n.title, n.url, n.source, n.published, n.symbol) for n in items],
        )
        added = max(cur.rowcount, 0)
        await cur.execute(
            "delete from news where published < now() - make_interval(days => %s)", (KEEP_NEWS_DAYS,)
        )
        return added


async def unread_news(pool: Pool, limit: int) -> list[dict[str, Any]]:
    """Headlines that the language model has not seen, the newest first. Old ones are not worth a call."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select id, title from news where kind is null and published > now() - interval '30 days'
               order by published desc limit %s""",
            (limit,),
        )
        return await cur.fetchall()


async def label_news(pool: Pool, items: list[HeadlineLabel]) -> int:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            "update news set kind = %s, serious = %s where id = %s",
            [(n.kind, n.serious, n.id) for n in items],
        )
        return max(cur.rowcount, 0)


async def news(pool: Pool, symbols: list[str], days: int) -> list[dict[str, Any]]:
    """The newest headlines, at most ten for each stock."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """select symbol, title, url, source, published, kind, serious from (
                 select *, row_number() over (partition by symbol order by published desc) as n
                 from news where symbol = any(%s) and published > now() - make_interval(days => %s)) x
               where n <= 10 order by symbol, published desc""",
            (symbols, days),
        )
        return await cur.fetchall()
