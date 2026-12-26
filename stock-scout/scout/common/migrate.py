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
