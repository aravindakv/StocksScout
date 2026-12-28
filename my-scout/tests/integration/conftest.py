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
