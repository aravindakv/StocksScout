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
