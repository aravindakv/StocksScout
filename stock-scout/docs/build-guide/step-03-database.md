# Step 3: The database

**Goal:** one Postgres in which each service has its own area and cannot read any other.

**More about it:** `docs/03-foundation.md`, sections 4 and 5

## Create

A throwaway Postgres and Redis for testing. They keep nothing when they stop.

**`docker-compose.test.yml`**

```yaml
# A throwaway Postgres and Redis, for the integration tests and for scripts/alone.py:
#   docker compose -f docker-compose.test.yml up -d --wait
name: stock-scout-test
services:
  postgres:
    image: postgres:17-alpine
    environment: { POSTGRES_DB: scout, POSTGRES_PASSWORD: test }
    ports: ["127.0.0.1:55432:5432"]
    tmpfs: [/var/lib/postgresql/data]
    healthcheck:
      test: [CMD-SHELL, "pg_isready -h 127.0.0.1 -U postgres -d scout"]
      interval: 1s
      retries: 60
  redis:
    image: redis:8-alpine
    command: [redis-server, --protected-mode, "no", --save, ""]
    ports: ["127.0.0.1:56379:6379"]
    healthcheck:
      test: [CMD, redis-cli, ping]
      interval: 1s
      retries: 60
```


**`scout/common/db.py`**

```python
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
```


The migration program applies each SQL file once, in the order of the names:

**`scout/common/migrate.py`**

```python
"""Applies db/migrations/*.sql once each, in name order, under an advisory lock.

Run it as the database owner before the services start:  python -m scout.common.migrate
"""

import os
import pathlib

import psycopg
from psycopg import sql

ROLES = ("marketdata", "screener", "agents", "gateway", "orders")


def main() -> None:
    folder = pathlib.Path(os.environ.get("MIGRATIONS_DIR", "db/migrations"))
    with psycopg.connect(os.environ["ADMIN_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("select pg_advisory_lock(727001)")  # two deployers cannot migrate at once
        for role in ROLES:
            password = os.environ[f"{role.upper()}_DB_PASSWORD"]
            exists = conn.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone()
            verb = sql.SQL("alter" if exists else "create")
            conn.execute(
                sql.SQL("{} role {} login password {}").format(
                    verb, sql.Identifier(role), sql.Literal(password)
                )
            )
        conn.execute(
            "create table if not exists schema_migrations "
            "(name text primary key, applied_at timestamptz default now())"
        )
        done = {r[0] for r in conn.execute("select name from schema_migrations")}
        for file in sorted(folder.glob("*.sql")):
            if file.name in done:
                continue
            with conn.transaction():  # a failed file leaves nothing behind
                conn.execute(file.read_text().encode())
                conn.execute("insert into schema_migrations (name) values (%s)", (file.name,))
            print(f"applied {file.name}")
        print("database is up to date")


if __name__ == "__main__":
    main()
```


**`db/migrations/001_schemas.sql`**

```sql
-- One schema and one login role per service. No role can read another service's tables.
create schema marketdata authorization marketdata;
create schema screener   authorization screener;
create schema agents     authorization agents;
alter role marketdata set search_path = marketdata;
alter role screener   set search_path = screener;
alter role agents     set search_path = agents;
revoke all on schema public from public;

create table marketdata.instruments (
    symbol            text primary key,
    name              text not null default '',
    instrument_token  bigint not null,
    active            boolean not null default true
);

create table marketdata.candles (
    symbol  text   not null references marketdata.instruments(symbol),
    date    date   not null,
    open    double precision not null,
    high    double precision not null,
    low     double precision not null,
    close   double precision not null,
    volume  bigint not null,
    primary key (symbol, date),
    check (low <= high and close > 0 and volume >= 0)
);

-- One row per symbol for each stored snapshot date. JSONB, so that a new feature
-- needs a code change but no schema migration.
create table marketdata.features (
    symbol  text  not null references marketdata.instruments(symbol),
    date    date  not null,
    data    jsonb not null,
    primary key (symbol, date)
);
create index features_date on marketdata.features (date);

-- Your own holdings. The latest sync replaces the previous one.
create table marketdata.holdings (
    symbol         text primary key,
    quantity       double precision not null,
    average_price  double precision not null,
    last_price     double precision not null,
    synced_at      timestamptz not null default now()
);

create table screener.custom_strategies (
    id          text primary key,
    name        text not null,
    definition  jsonb not null,
    created_at  timestamptz not null default now()
);

create table screener.runs (
    id           uuid primary key,
    strategy_id  text not null,
    request      jsonb not null,
    as_of        date not null,
    matched      integer not null,
    symbols      text[] not null,
    created_at   timestamptz not null default now()
);

create table agents.jobs (
    id           uuid primary key,
    question     text not null,
    status       text not null check (status in ('queued','running','done','refused','failed')),
    result       jsonb,
    created_at   timestamptz not null default now(),
    finished_at  timestamptz
);

-- Every message one agent sends another. This is the audit trail.
create table agents.messages (
    job_id      uuid not null references agents.jobs(id) on delete cascade,
    seq         integer not null,
    sender      text not null,
    recipient   text not null,
    kind        text not null,
    payload     jsonb not null,
    created_at  timestamptz not null default now(),
    primary key (job_id, seq)
);

alter table marketdata.instruments owner to marketdata;
alter table marketdata.candles owner to marketdata;
alter table marketdata.features owner to marketdata;
alter table marketdata.holdings owner to marketdata;
alter table screener.custom_strategies owner to screener;
alter table screener.runs owner to screener;
alter table agents.jobs owner to agents;
alter table agents.messages owner to agents;
```


**`db/migrations/002_users_idempotency_observability.sql`**

```sql
-- People who may sign in. Owned by the gateway.
create schema gateway authorization gateway;
alter role gateway set search_path = gateway;
create table gateway.users (
    username       text primary key check (username ~ '^[a-z0-9_.-]{2,40}$'),
    password_hash  text not null,
    role           text not null check (role in ('viewer', 'analyst', 'admin')),
    disabled       boolean not null default false,
    created_at     timestamptz not null default now()
);
alter table gateway.users owner to gateway;

-- Who asked, and whether the answer may say which stocks are held.
alter table agents.jobs add column owner text not null default 'admin';
alter table agents.jobs add column may_see_holdings boolean not null default true;
-- The same key from the same person always means the same question.
alter table agents.jobs add column idempotency_key text;
create unique index jobs_idempotency on agents.jobs (owner, idempotency_key);
create index jobs_created on agents.jobs (created_at);

-- One row for each call to a language model.
create table agents.llm_calls (
    id              bigint generated always as identity primary key,
    job_id          uuid references agents.jobs(id) on delete cascade,
    agent           text not null,
    model           text not null,
    prompt_version  text not null,
    outcome         text not null,
    input_tokens    integer not null default 0,
    output_tokens   integer not null default 0,
    cost_usd        numeric(12, 6) not null default 0,
    latency_ms      integer not null default 0,
    created_at      timestamptz not null default now()
);
create index llm_calls_created on agents.llm_calls (created_at);
alter table agents.llm_calls owner to agents;

-- Which version of a strategy produced a result.
alter table screener.runs add column strategy_version text not null default '';
create index runs_created on screener.runs (created_at);
```


**`db/migrations/003_orders.sql`**

```sql
alter table marketdata.instruments add column tick_size double precision not null default 0.05;

-- Order plans. A plan is a proposal: nothing in Docker can turn it into an order. The order desk
-- on the host reads it, shows it to you, and places the orders after you confirmed them there.
create schema orders authorization orders;
alter role orders set search_path = orders;

create table orders.plans (
    id               uuid primary key,
    owner            text not null,
    idempotency_key  text not null,
    status           text not null default 'waiting' check (status in ('waiting', 'claimed', 'cancelled')),
    as_of            date not null,
    created_at       timestamptz not null default now(),
    expires_at       timestamptz not null,
    claimed_at       timestamptz,
    unique (owner, idempotency_key)
);

create table orders.lines (
    plan_id      uuid not null references orders.plans(id) on delete cascade,
    line         integer not null,
    symbol       text not null,
    name         text not null,
    quantity     integer not null check (quantity > 0),
    last_close   numeric(14, 4) not null,
    limit_price  numeric(14, 4) not null check (limit_price > 0),
    tick_size    numeric(10, 4) not null,
    state        text not null default 'waiting',
    order_id     text,
    message      text not null default '',
    updated_at   timestamptz not null default now(),
    primary key (plan_id, line),
    unique (plan_id, symbol)
);
alter table orders.plans owner to orders;
alter table orders.lines owner to orders;
```


**`db/migrations/004_live_accounts_news_sells.sql`**

```sql
-- Live prices: only the latest one for each stock.
create table marketdata.quotes (
    symbol          text primary key references marketdata.instruments(symbol) on delete cascade,
    price           double precision not null check (price > 0),
    previous_close  double precision not null check (previous_close > 0),
    open            double precision,
    at              timestamptz not null
);

-- Company accounts from files that the user imported.
create table marketdata.accounts (
    symbol       text primary key references marketdata.instruments(symbol) on delete cascade,
    data         jsonb not null,
    source       text not null,
    imported_at  timestamptz not null default now()
);

-- Headlines only, with a link to the full text.
create table marketdata.news (
    id         bigint generated always as identity primary key,
    symbol     text not null references marketdata.instruments(symbol) on delete cascade,
    title      text not null,
    url        text not null,
    source     text not null,
    published  timestamptz not null,
    unique (symbol, url, title)
);
create index news_by_stock on marketdata.news (symbol, published desc);
alter table marketdata.quotes owner to marketdata;
alter table marketdata.accounts owner to marketdata;
alter table marketdata.news owner to marketdata;

-- Plans can now also sell holdings, or protect them with a stop-loss.
alter table orders.plans add column kind text not null default 'buy' check (kind in ('buy', 'sell', 'stop'));
alter table orders.lines add column trigger_price numeric(14, 4) check (trigger_price > 0);
```


**`db/migrations/005_language_model.sql`**

```sql
-- What the language model says about a headline. Empty until it has read it.
alter table marketdata.news add column kind text;
alter table marketdata.news add column serious boolean;
create index news_unread on marketdata.news (published desc) where kind is null;

-- A job can also explain one suggestion, and it knows whether the owner of the installation asked.
alter table agents.jobs add column symbol text;
alter table agents.jobs add column is_owner boolean not null default false;
```


**`db/migrations/006_prices_within_the_day.sql`**

```sql
-- Prices in steps of five minutes, for the graphs of one day and five days. Kept for about two weeks.
create table marketdata.minutes (
    symbol  text not null references marketdata.instruments(symbol) on delete cascade,
    at      timestamptz not null,
    open    double precision not null,
    high    double precision not null,
    low     double precision not null,
    close   double precision not null check (close > 0),
    volume  bigint,                          -- unknown while the price comes from the live program
    live    boolean not null default false,  -- true: put together today, to be replaced after the close
    primary key (symbol, at)
);
alter table marketdata.minutes owner to marketdata;
```


**`db/migrations/007_sectors_sizes_trades.sql`**

```sql
-- What a company does and how large it is, to spread the money.
alter table marketdata.instruments add column sector text not null default '';
alter table marketdata.instruments add column size text check (size in ('Large', 'Mid', 'Small'));

-- Your own purchases and sales from Zerodha's tradebook. The tax depends on when you bought.
create table marketdata.trades (
    trade_id  text not null,
    symbol    text not null,
    day       date not null,
    side      text not null check (side in ('buy', 'sell')),
    quantity  double precision not null check (quantity > 0),
    price     double precision not null check (price >= 0),
    primary key (day, trade_id, symbol, side)
);
alter table marketdata.trades owner to marketdata;
```


The tests start with an empty database each time:

**`tests/integration/conftest.py`**

```python
import os
import subprocess
import sys

import psycopg
import pytest

HOST = os.environ.get("TEST_DB", "localhost:55432")
DB = f"{HOST}/scout_test"  # its own database, so that a test never deletes what scripts/alone.py loaded
ADMIN = f"postgresql://postgres:test@{DB}"
SERVICES = ("marketdata", "screener", "agents", "gateway", "orders")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    with psycopg.connect(f"postgresql://postgres:test@{HOST}/scout", autocommit=True) as c:
        if not c.execute("select 1 from pg_database where datname = 'scout_test'").fetchone():
            c.execute("create database scout_test")
    with psycopg.connect(ADMIN, autocommit=True) as c:
        for s in SERVICES:
            c.execute(f"drop schema if exists {s} cascade")
        c.execute("drop table if exists schema_migrations")
    env = os.environ | {"ADMIN_DATABASE_URL": ADMIN} | {f"{r.upper()}_DB_PASSWORD": "pw" for r in SERVICES}
    for _ in range(2):  # the second run must change nothing
        subprocess.run([sys.executable, "-m", "scout.common.migrate"], env=env, check=True)


@pytest.fixture(scope="session")
def url():
    return lambda role: f"postgresql://{role}:pw@{DB}"
```


**`tests/integration/test_migrations.py`**

```python
"""The database after the migrations: one schema per service, closed to all others."""

import psycopg
import pytest

from tests.integration.conftest import ADMIN, SERVICES

pytestmark = pytest.mark.integration


def test_every_file_was_applied_once():  # the fixture `migrated` ran the program twice
    with psycopg.connect(ADMIN) as c:
        names = [r[0] for r in c.execute("select name from schema_migrations order by name")]
    assert len(names) >= 3 and names == sorted(set(names))


@pytest.mark.parametrize("role", SERVICES)
def test_a_role_works_in_its_own_schema_and_in_no_other(url, role):
    tables = "select table_schema, table_name from information_schema.tables where table_schema = any(%s)"
    with psycopg.connect(ADMIN) as admin:
        found = admin.execute(tables, (list(SERVICES),)).fetchall()
    assert {s for s, _ in found} == set(SERVICES)
    with psycopg.connect(url(role), autocommit=True) as c:
        for schema, table in found:
            query = psycopg.sql.SQL("select count(*) from {}").format(psycopg.sql.Identifier(schema, table))
            if schema == role:
                c.execute(query)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(query)
```


This helper starts single services later on. In this step you use only its `db` command.

**`scripts/alone.py`**

```python
"""Starts ONE service by itself, on a throwaway database with invented prices, so that you can try it
before the rest exists. For learning only: the running system uses docker-compose.yml.

  docker compose -f docker-compose.test.yml up -d --wait     throwaway Postgres and Redis
  .venv/bin/python scripts/alone.py db                       create the tables
  .venv/bin/python scripts/alone.py marketdata               start a service (Ctrl+C stops it); also
                                                             screener, agents, worker, orders, gateway
  .venv/bin/python scripts/alone.py load                     send 60 invented stocks to market data
  .venv/bin/python scripts/alone.py sync                     real prices instead, after `kite auth login`; also
                                                             download, import and live. They need the
                                                             gateway, and take the options of scripts/*.sh
  .venv/bin/python scripts/alone.py call screener POST /v1/screens '{"strategy_id": "golden_cross"}'
"""

import json
import os
import secrets
import subprocess
import sys
from datetime import date

import httpx

PROGRAMS = {"sync": "sync", "download": "downloads", "import": "imports", "live": "live"}  # from step 12 on
PORTS = {"marketdata": 8001, "screener": 8002, "agents": 8003, "orders": 8004, "gateway": 8005}
TOKEN = "only-for-trying-one-service-alone"  # noqa: S105 - protects invented data on this computer
DB = "localhost:55432/scout"


def environment(role: str) -> dict[str, str]:
    urls = {f"{name.upper()}_URL": f"http://127.0.0.1:{port}" for name, port in PORTS.items()}
    return {
        **os.environ, **urls, "INTERNAL_TOKEN": TOKEN, "DATABASE_URL": f"postgresql://{role}:pw@{DB}",
        "REDIS_URL": "redis://localhost:56379/0", "LLM_PROVIDER": "stub",
    }  # fmt: skip


def run(argv: list[str], env: dict[str, str]) -> int:
    try:
        return subprocess.run([sys.executable, "-m", *argv], env=env, check=False).returncode  # noqa: S603
    except KeyboardInterrupt:
        return 0


def load() -> None:
    from scout_sdk.sample import demo_classes, demo_holdings, demo_minutes, demo_trades, demo_universe

    stocks = demo_universe(date.today(), 60)
    url = f"http://127.0.0.1:{PORTS['marketdata']}/v1"
    with httpx.Client(headers={"x-internal-token": TOKEN}, timeout=60, trust_env=False) as c:
        listed = [{"symbol": s, "name": n, "instrument_token": t} for s, n, t, _ in stocks]
        c.put(f"{url}/instruments", json=listed).raise_for_status()
        c.put(f"{url}/classes", json=demo_classes(stocks)).raise_for_status()
        for s, _, _, rows in stocks:
            body = {"symbol": s, "mode": "replace", "candles": rows}
            c.put(f"{url}/candles", json=body).raise_for_status()
            days = {"symbol": s, "first": rows[-5][0], "last": rows[-1][0], "bars": demo_minutes(rows)}
            c.put(f"{url}/minutes", json=days).raise_for_status()
        c.put(f"{url}/holdings", json=demo_holdings(stocks)).raise_for_status()
        c.put(f"{url}/trades", json=demo_trades(stocks)).raise_for_status()
    print(f"loaded {len(stocks)} invented stocks")


def call(service: str, method: str, path: str, body: str = "") -> int:
    headers = {"x-internal-token": TOKEN}
    try:
        r = httpx.request(method, f"http://127.0.0.1:{PORTS[service]}{path}", headers=headers, timeout=130,
                          json=json.loads(body) if body else None, trust_env=False)  # fmt: skip
    except httpx.ConnectError:
        print(f"{service} does not run. Start it in another terminal: scripts/alone.py {service}")
        return 1
    print(f"HTTP {r.status_code}")
    print(json.dumps(r.json(), indent=2, ensure_ascii=False))
    return 0


def main(args: list[str]) -> int:
    match args:
        case ["db"]:
            passwords = {
                f"{r}_DB_PASSWORD": "pw" for r in ("MARKETDATA", "SCREENER", "AGENTS", "GATEWAY", "ORDERS")
            }
            admin = {"ADMIN_DATABASE_URL": f"postgresql://postgres:test@{DB}"}
            return run(["scout.common.migrate"], os.environ | admin | passwords)
        case ["load"]:
            load()
        case ["call", service, method, path, *body] if service in PORTS and len(body) < 2:
            return call(service, method, path, *body)
        case [program, *options] if program in PROGRAMS:
            env = os.environ | {"SCOUT_URL": f"http://127.0.0.1:{PORTS['gateway']}", "INGEST_KEY": TOKEN}
            env.setdefault("STOCKS", "list")  # the throwaway database lies in memory
            return run([f"scout.collector.{PROGRAMS[program]}", *options], env)
        case ["worker"]:
            return run(["scout.agents.worker"], environment("agents"))
        case [service] if service in PORTS:
            env = environment(service)
            if service == "gateway":
                import psycopg

                from scout.gateway.security import hash_password

                with psycopg.connect(env["DATABASE_URL"]) as c:  # each start makes a new first user
                    c.execute("delete from users")
                password = secrets.token_urlsafe(9)
                print(
                    f"sign in at http://127.0.0.1:{PORTS[service]} as admin, password {password}", flush=True
                )
                env["SCOUT_PASSWORD_HASH"] = hash_password(password)
                env |= {
                    k: secrets.token_urlsafe(32) for k in ("SESSION_SECRET", "DESK_KEY", "BRIDGE_KEY")
                } | {"INGEST_KEY": TOKEN}
            port = str(PORTS[service])
            return run(["uvicorn", f"scout.{service}.app:app", "--port", port, "--no-access-log"], env)
        case _:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```


## Test this step

```bash test
docker compose -f docker-compose.test.yml up -d --wait
.venv/bin/python -m pytest -q -m integration tests/integration/test_migrations.py
```

Expected: `6 passed`. The tests sign in as each service and check that the tables of all others are closed.

## Try it by hand

```bash
.venv/bin/python scripts/alone.py db
docker compose -f docker-compose.test.yml exec postgres psql -U postgres scout -c "\dn"
docker compose -f docker-compose.test.yml exec postgres psql -U postgres scout -c "\dt marketdata.*"
```

The first command says `database is up to date`, because the tests have already created everything. The second lists the areas `agents`, `gateway`, `marketdata`, `orders` and `screener`, plus `public`, which Postgres always has.

**Experiment:** run `scripts/alone.py db` again. Nothing changes. That is idempotency: doing it twice has the same effect as doing it once.

## If it fails

| You see | Do this |
|---|---|
| `connection refused … 55432` | The throwaway database is not running. Repeat the first line of the test |
| `port is already allocated` | Another program uses 55432 or 56379. Stop it, or change the left number in `docker-compose.test.yml`, in `tests/integration/conftest.py` and in `scripts/alone.py` |

## Done

Stop the database when you take a break: `docker compose -f docker-compose.test.yml down`

```bash
git add . && git commit -m "Step 3: database"
```
