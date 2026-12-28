# 11 Run it with Docker

## 1. The image

**`Dockerfile`**

```dockerfile
# One Dockerfile, one image per service. SERVICE picks the extra packages:
#   docker build --build-arg SERVICE=screener -t stock-scout/screener .
ARG BASE_IMAGE=python:3.13-slim
FROM ${BASE_IMAGE} AS build
ARG SERVICE
WORKDIR /src
RUN python -m venv /venv
# Dependencies first: this layer is rebuilt only when pyproject.toml changes, not on every code edit.
COPY pyproject.toml ./
RUN mkdir scout scout_sdk && touch scout/__init__.py scout_sdk/__init__.py && /venv/bin/pip install --no-cache-dir ".[${SERVICE}]" \
    && /venv/bin/pip uninstall -y stock-scout \
    && rm -rf build ./*.egg-info # or the empty placeholder files would end up in the image
COPY scout ./scout
COPY scout_sdk ./scout_sdk
RUN /venv/bin/pip install --no-cache-dir --no-deps .

FROM ${BASE_IMAGE}
RUN useradd --system --uid 10001 --no-create-home scout
COPY --from=build /venv /venv
COPY db /app/db
WORKDIR /app
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
EXPOSE 8000
```


**`.dockerignore`**

```text
*
!pyproject.toml
!scout
!scout_sdk
!db
**/__pycache__
```


One Dockerfile builds one image per service. The final image contains no build tools, and its process runs as an ordinary user.

## 2. The load balancer

**`deploy/nginx/default.conf`**

```nginx
# Load balancer in front of the gateway replicas.
# Docker's DNS returns one address per running replica. The answer is refreshed every 5 seconds,
# so replicas that the autoscaler adds or removes are noticed without a reload.
resolver 127.0.0.11 valid=5s ipv6=off;

limit_req_zone $binary_remote_addr zone=per_ip:10m rate=20r/s;

log_format json escape=json
  '{"time":"$time_iso8601","ip":"$remote_addr","method":"$request_method","path":"$uri","status":$status,'
  '"seconds":$request_time,"replica":"$upstream_addr","request_id":"$request_id"}';

server {
    listen 8080;
    server_tokens off;
    access_log /dev/stdout json;
    client_max_body_size 4m;

    set $gateway http://gateway:8000;

    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Request-ID $request_id;
    proxy_connect_timeout 2s;
    proxy_read_timeout 130s;
    # If one replica refuses the connection, try the next one.
    proxy_next_upstream error timeout http_503;
    proxy_next_upstream_tries 2;

    location = /lb-health { access_log off; return 200 "ok\n"; }

    # Metrics and health details are for the inside only.
    location ~ ^/(metrics|healthz|readyz)$ { return 404; }

    # The collector sends hundreds of requests in a row and has its own key.
    location /api/ingest/ { proxy_pass $gateway; }

    location / {
        limit_req zone=per_ip burst=40 nodelay;
        limit_req_status 429;
        proxy_pass $gateway;
    }
}
```


## 3. The system

**`docker-compose.yml`**

```yaml
name: stock-scout

x-hardening: &hardening
  restart: unless-stopped
  read_only: true
  tmpfs: [/tmp]
  cap_drop: [ALL]
  security_opt: ["no-new-privileges:true"]
  logging: { driver: json-file, options: { max-size: 10m, max-file: "3" } }

x-api-health: &api-health
  # start_interval checks often while the container starts, interval seldom afterwards
  test: [CMD, python, -c, "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/readyz', timeout=3)"]
  interval: 15s
  timeout: 5s
  retries: 3
  start_period: 90s
  start_interval: 2s

x-common-env: &common-env
  LOG_LEVEL: ${LOG_LEVEL:-INFO}
  INTERNAL_TOKEN: ${INTERNAL_TOKEN:?run scripts/make_env.py first}
  REDIS_URL: redis://:${REDIS_PASSWORD}@redis:6379/0
  MARKETDATA_URL: http://marketdata:8000
  SCREENER_URL: http://screener:8000
  AGENTS_URL: http://agents:8000
  ORDERS_URL: http://orders:8000
  PLUGINS_DIR: /plugins

services:
  # ---------- entry point ----------
  loadbalancer:
    <<: *hardening
    image: nginxinc/nginx-unprivileged:1.28-alpine
    ports: ["127.0.0.1:${PORT:-8080}:8080"] # reachable from this computer only
    volumes: ["./deploy/nginx/default.conf:/etc/nginx/conf.d/default.conf:ro"]
    networks: [public, edge]
    depends_on: { gateway: { condition: service_healthy } }
    mem_limit: 64m

  # ---------- stateless services: add replicas freely ----------
  gateway:
    <<: *hardening
    build: { context: ., args: { SERVICE: gateway } }
    command: [uvicorn, "scout.gateway.app:app", --host, 0.0.0.0, --port, "8000", --no-access-log, --no-server-header]
    environment:
      <<: *common-env
      DATABASE_URL: postgresql://gateway:${GATEWAY_DB_PASSWORD}@postgres:5432/scout
      SCOUT_USER: ${SCOUT_USER} # the first admin; later people are added with scout.gateway.users
      SCOUT_PASSWORD_HASH: ${SCOUT_PASSWORD_HASH}
      SESSION_SECRET: ${SESSION_SECRET}
      INGEST_KEY: ${INGEST_KEY}
      DESK_KEY: ${DESK_KEY:?run scripts/make_env.py first}
      BRIDGE_KEY: ${BRIDGE_KEY:?run scripts/make_env.py first}
      LLM_PROVIDER: ${LLM_PROVIDER:-stub}
      COOKIE_SECURE: ${COOKIE_SECURE:-false}
      USER_REQUESTS_PER_MINUTE: ${USER_REQUESTS_PER_MINUTE:-120}
      LOGIN_ATTEMPTS_PER_MINUTE: ${LOGIN_ATTEMPTS_PER_MINUTE:-5}
    healthcheck: *api-health
    networks: [edge, services, data]
    depends_on:
      migrate: { condition: service_completed_successfully }
      redis: { condition: service_healthy }
    deploy: { replicas: 2 }
    cpus: 1
    mem_limit: 256m

  marketdata:
    <<: *hardening
    build: { context: ., args: { SERVICE: marketdata } }
    command: [uvicorn, "scout.marketdata.app:app", --host, 0.0.0.0, --port, "8000", --no-access-log, --no-server-header]
    environment:
      <<: *common-env
      DATABASE_URL: postgresql://marketdata:${MARKETDATA_DB_PASSWORD}@postgres:5432/scout
    volumes: ["./plugins:/plugins:ro"] # drop a file in, and every replica picks it up
    healthcheck: *api-health
    networks: [services, data]
    depends_on: { migrate: { condition: service_completed_successfully } }
    cpus: 1
    mem_limit: 512m

  screener:
    <<: *hardening
    build: { context: ., args: { SERVICE: screener } }
    command: [uvicorn, "scout.screener.app:app", --host, 0.0.0.0, --port, "8000", --no-access-log, --no-server-header]
    environment:
      <<: *common-env
      DATABASE_URL: postgresql://screener:${SCREENER_DB_PASSWORD}@postgres:5432/scout
    volumes: ["./plugins:/plugins:ro"] # drop a file in, and every replica picks it up
    healthcheck: *api-health
    networks: [services, data]
    depends_on: { migrate: { condition: service_completed_successfully } }
    deploy: { replicas: 2 }
    cpus: 1
    mem_limit: 1g # five years of month ends for all stocks of NSE take about 450 MB

  agents:
    <<: *hardening
    build: { context: ., args: { SERVICE: agents } }
    image: stock-scout-agents
    command: [uvicorn, "scout.agents.app:app", --host, 0.0.0.0, --port, "8000", --no-access-log, --no-server-header]
    environment: &agents-env
      <<: *common-env
      DATABASE_URL: postgresql://agents:${AGENTS_DB_PASSWORD}@postgres:5432/scout
      LLM_PROVIDER: ${LLM_PROVIDER:-stub}
      PLANNER_MODEL: ${PLANNER_MODEL:-}
      ANALYST_MODEL: ${ANALYST_MODEL:-}
      DAILY_BUDGET_USD: ${DAILY_BUDGET_USD:-0.50}
      CLAUDE_CALLS_PER_DAY: ${CLAUDE_CALLS_PER_DAY:-150}
    healthcheck: *api-health
    networks: [services, data]
    depends_on:
      migrate: { condition: service_completed_successfully }
      redis: { condition: service_healthy }
    cpus: 1
    mem_limit: 256m

  worker:
    <<: *hardening
    image: stock-scout-agents # the same image with another command
    pull_policy: never
    command: [python, -m, scout.agents.worker]
    environment:
      <<: *agents-env
      ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY:-} # only for LLM_PROVIDER=anthropic
      OPENAI_API_KEY: ${OPENAI_API_KEY:-} # only for LLM_PROVIDER=openai
      KEEP_JOBS_DAYS: ${KEEP_JOBS_DAYS:-90}
    healthcheck:
      test: [CMD, python, -c, "import urllib.request as u; u.urlopen('http://127.0.0.1:9100', timeout=3)"]
      interval: 15s
      timeout: 5s
      retries: 3
      start_period: 90s
      start_interval: 2s
    networks: [services, data, internet] # the only service that may reach the internet
    depends_on:
      agents: { condition: service_healthy }
      screener: { condition: service_healthy }
      marketdata: { condition: service_healthy }
    stop_grace_period: 250s # lets a running job finish
    cpus: 1
    mem_limit: 512m

  orders: # keeps order plans; it cannot reach Kite and runs no plug-ins
    <<: *hardening
    build: { context: ., args: { SERVICE: orders } }
    command: [uvicorn, "scout.orders.app:app", --host, 0.0.0.0, --port, "8000", --no-access-log, --no-server-header]
    environment:
      <<: *common-env
      DATABASE_URL: postgresql://orders:${ORDERS_DB_PASSWORD}@postgres:5432/scout
      MAX_ORDER_INR: ${MAX_ORDER_INR:-50000}
      MAX_PLAN_INR: ${MAX_PLAN_INR:-200000}
    healthcheck: *api-health
    networks: [services, data]
    depends_on: { migrate: { condition: service_completed_successfully } }
    cpus: 1
    mem_limit: 256m

  # ---------- state ----------
  migrate:
    build: { context: ., args: { SERVICE: migrate } }
    command: [python, -m, scout.common.migrate]
    environment:
      ADMIN_DATABASE_URL: postgresql://postgres:${POSTGRES_PASSWORD}@postgres:5432/scout
      MARKETDATA_DB_PASSWORD: ${MARKETDATA_DB_PASSWORD}
      SCREENER_DB_PASSWORD: ${SCREENER_DB_PASSWORD}
      AGENTS_DB_PASSWORD: ${AGENTS_DB_PASSWORD}
      GATEWAY_DB_PASSWORD: ${GATEWAY_DB_PASSWORD:?run scripts/make_env.py first}
      ORDERS_DB_PASSWORD: ${ORDERS_DB_PASSWORD:?run scripts/make_env.py first}
    networks: [data]
    depends_on: { postgres: { condition: service_healthy } }

  postgres:
    image: postgres:17-alpine
    restart: unless-stopped
    environment: { POSTGRES_DB: scout, POSTGRES_PASSWORD: "${POSTGRES_PASSWORD}" }
    volumes: ["pgdata:/var/lib/postgresql/data"]
    healthcheck:
      test: [CMD-SHELL, "pg_isready -h 127.0.0.1 -U postgres -d scout"]
      interval: 10s
      timeout: 3s
      retries: 5
      start_period: 60s
      start_interval: 2s
    networks: [data]
    shm_size: 128m
    mem_limit: 1g

  redis:
    image: redis:8-alpine
    restart: unless-stopped
    # Writes are appended to disk, so queued questions survive a restart. noeviction: a full
    # Redis must report an error, not silently drop a job.
    command: [redis-server, --requirepass, "${REDIS_PASSWORD}", --appendonly, "yes", --maxmemory, 128mb, --maxmemory-policy, noeviction]
    environment: { REDIS_PASSWORD: "${REDIS_PASSWORD}" }
    volumes: ["redisdata:/data"]
    healthcheck:
      test: [CMD-SHELL, "REDISCLI_AUTH=\"$$REDIS_PASSWORD\" redis-cli ping | grep -q PONG"]
      interval: 10s
      timeout: 3s
      retries: 5
      start_period: 20s
      start_interval: 1s
    networks: [data]
    mem_limit: 192m

  # ---------- optional: docker compose --profile monitoring up -d ----------
  prometheus:
    <<: *hardening
    profiles: [monitoring]
    image: prom/prometheus:v3.5.0
    command: [--config.file=/etc/prometheus/prometheus.yml, --storage.tsdb.path=/prometheus, --storage.tsdb.retention.time=35d]
    ports: ["127.0.0.1:9090:9090"]
    volumes: ["./deploy/prometheus:/etc/prometheus:ro", "promdata:/prometheus"]
    networks: [public, services]
    mem_limit: 512m

networks:
  public: {} # needed to publish a port on this computer
  internet: {}
  # Internal networks have no route to the internet.
  edge: { internal: true }
  services: { internal: true }
  data: { internal: true }

volumes:
  pgdata: {}
  redisdata: {}
  promdata: {}
```


**Networks.** The database, the queue and most services are on networks without internet access. Only the worker can call out, for a language model with an API key. With your Claude subscription, `scripts/claude.sh` on the computer does that instead. The page is offered on `127.0.0.1`, so other devices in your network cannot open it.

**Plug-ins.** The folder `plugins/` is mounted read-only into the screener and market-data containers. All copies see the same files.

**Hardening.** Services run with a read-only file system, without special rights, and with a memory limit each.

**Order of start.** The migration waits for the database, the services wait for the migration, and the load balancer waits for a gateway.

## 4. Secrets

**`scripts/make_env.py`**

```python
"""Creates .env with fresh random secrets. You choose only the password for the web page.

Run it with the project's virtual environment:  python scripts/make_env.py
"""

import getpass
import os
import pathlib
import secrets
import sys

from scout.gateway.security import hash_password

TEMPLATE = """# Created by scripts/make_env.py. Never commit this file.
PORT=8080
LOG_LEVEL=INFO

SCOUT_USER={user}
SCOUT_PASSWORD_HASH={password_hash}
# Set to true only when you serve the page over HTTPS.
COOKIE_SECURE=false

# Language model (guide 18):
#   stub         none, costs nothing
#   claude-plan  your own Claude subscription, through scripts/claude.sh
#   anthropic    the Claude API, billed for each call, needs ANTHROPIC_API_KEY
#   openai       the OpenAI API, billed for each call, needs OPENAI_API_KEY
LLM_PROVIDER=stub
ANTHROPIC_API_KEY=
OPENAI_API_KEY=
# Empty = a small model for questions and headlines, a large one for texts and explanations.
PLANNER_MODEL=
ANALYST_MODEL=
# The most that an API may cost in a day, and the most calls to your subscription in a day.
DAILY_BUDGET_USD=0.50
CLAUDE_CALLS_PER_DAY=150

# Which stocks to load: all = every company on NSE; list = only those in data/universe.csv.
STOCKS=all

# Company accounts for scripts/download.sh, from the free plan of https://indianapi.in (guide 17).
INDIANAPI_KEY=

# Order desk (guide 16). false = practice, nothing is sent. true = confirmed orders are REAL.
DESK_LIVE=false
DESK_MAX_ORDER_INR=25000
DESK_MAX_DAY_INR=100000
DESK_MAX_SELL_ORDER_INR=100000
DESK_MAX_SELL_DAY_INR=200000
DESK_HAS_DDPI=false

"""
RANDOM = (
    "SESSION_SECRET INTERNAL_TOKEN INGEST_KEY REDIS_PASSWORD POSTGRES_PASSWORD "
    "MARKETDATA_DB_PASSWORD SCREENER_DB_PASSWORD AGENTS_DB_PASSWORD GATEWAY_DB_PASSWORD "
    "ORDERS_DB_PASSWORD DESK_KEY BRIDGE_KEY"
).split()


def main() -> None:
    path = pathlib.Path(".env")
    if path.exists():
        sys.exit(".env exists already. The database keeps its old passwords, so edit the file instead.")
    user = input("User name for the web page [admin]: ").strip() or "admin"
    password = getpass.getpass("Password (12 characters or more): ")
    if len(password) < 12:
        sys.exit("The password is too short.")
    if password != getpass.getpass("Repeat the password: "):
        sys.exit("The passwords differ.")
    text = TEMPLATE.format(user=user, password_hash=hash_password(password))
    text += "".join(f"{name}={secrets.token_hex(32)}\n" for name in RANDOM)
    # Create the file readable by you only, before the secrets are in it.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    print("Wrote .env")


if __name__ == "__main__":
    main()
```


```bash
.venv/bin/python scripts/make_env.py
```

It writes `.env` with random passwords for everything internal, readable by you only. Do not commit this file. If you delete it, the database volume still has the old passwords.

## 5. Start

```bash
docker compose up -d --build --wait
docker compose ps
```

The first build downloads the images and takes some minutes. Expected result:

```text
NAME                         STATUS
stock-scout-agents-1         Up 6 seconds (healthy)
stock-scout-gateway-1        Up 7 seconds (healthy)
stock-scout-gateway-2        Up 7 seconds (healthy)
stock-scout-loadbalancer-1   Up 4 seconds
stock-scout-marketdata-1     Up 5 seconds (healthy)
stock-scout-orders-1         Up 6 seconds (healthy)
stock-scout-postgres-1       Up 9 seconds (healthy)
stock-scout-redis-1          Up 9 seconds (healthy)
stock-scout-screener-1       Up 20 seconds (healthy)
stock-scout-screener-2       Up 19 seconds (healthy)
stock-scout-worker-1         Up 2 seconds (healthy)
```

The screener takes longest to start, because it checks all plug-ins first. All containers together used about 0.7 GB of memory at rest.

## 6. Load data and open the page

```bash
scripts/sync.sh --demo      # invented stocks
```

Open <http://localhost:8080>, sign in, and run a screen. When that works, install the loader for the real data:

```bash
kite auth login
scripts/loader.sh install
```

**From now on, `docker compose up -d --build --wait` is enough.** The loader is a small program on your computer that starts with it. It notices that Stock Scout runs, and loads what is missing or old:

| What | When |
|---|---|
| Prices, holdings, sectors | A new trading day is complete (after 16:00), `data/universe.csv` changed, or the database is empty |
| Live prices | 09:15 to 15:30, Monday to Friday |
| Announcements | Every hour from 07:00 to 23:00 |
| Large, mid, small caps; company accounts | Once a day; the sources themselves are asked less often (guide 17) |
| Your tradebooks | A file in `data/trades/` is new or changed |

- `--wait` waits for the containers, not for the data. With 27 stocks the data follows within about two minutes. The first load of all 2,400 companies takes one to two hours, because Kite limits the speed. The largest come first, the page says how far it is, and you can use what is there already. With `STOCKS=list` in `.env`, only the stocks in `data/universe.csv` are loaded.
- The data stays when you stop the containers. Only `docker compose down --volumes` deletes it, and then the loader fills the new database.
- **Signing in to Kite stays with you, once a day.** Zerodha ends the session at about 06:00. The page tells you when it is needed, and the loader continues some seconds after `kite auth login`.
- Why not in a container? The Kite session can place orders, so it stays outside Docker.
- After a change in the code of the loader or the downloads: `scripts/loader.sh restart`.

**`scout/collector/loader.py`**

```python
"""Keeps the running system filled with real data, without a command from you.

  python -m scout.collector.loader        runs until you stop it (scripts/loader.sh does this for you)

It looks every ten seconds whether Stock Scout answers. While it does, everything that is missing or old
is loaded: prices and holdings after the close, live prices during market hours, announcements every
hour, sizes and company accounts once a day, and the tradebooks in data/trades. A new, empty database
is filled from the beginning. If the containers are stopped, it waits.

It starts the same programs as scripts/sync.sh and the others, one at a time for Kite and one at a time
for everything else. It runs on the computer, not in Docker, because the Kite session could place orders
and must not enter a container. Signing in to Kite stays with you, once a day: kite auth login
"""

import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx
import structlog

from scout.collector import classes
from scout.collector.live import market_open
from scout.collector.sync import Scout, last_complete_day, read_universe
from scout.common.service import configure_logging

log = structlog.get_logger()
IST = ZoneInfo("Asia/Kolkata")
PAUSE = 10.0
UNIVERSE, TRADES, ENV = pathlib.Path("data/universe.csv"), pathlib.Path("data/trades"), pathlib.Path(".env")
NEEDS_LOGIN = 2  # exit code of sync and live
AGAIN = {"sync": 15, "live": 5, "login": 10, "accounts": 360}  # minutes after a failure; others 30
PROGRAMS = {
    "sync": ["sync"], "live": ["live"], "sizes": ["downloads", "sizes"], "news": ["downloads", "news"],
    "accounts": ["downloads", "accounts"], "trades": ["imports", "trades"],
}  # fmt: skip


class Process(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...


@dataclass
class Running:
    name: str
    mark: Hashable
    process: Process
    stopped: bool = False  # by the loader itself, so that is no failure


def read_env(path: pathlib.Path = ENV) -> dict[str, str]:
    if not path.exists():
        return {}
    lines = [
        x.split("=", 1) for x in path.read_text(encoding="utf-8").splitlines() if "=" in x and x[0] != "#"
    ]
    return {k.strip(): v.strip() for k, v in lines}


def kite_changed() -> float:
    """When Kite's file with the session was last written. Only its date is looked at, never its content."""
    path = pathlib.Path(os.environ.get("KITE_CONFIG") or "~/.config/kite/config.json").expanduser()
    return path.stat().st_mtime if path.exists() else 0.0


@dataclass
class Loader:
    """Decides what to start. Clock, programs and the Kite file come from outside, so it can be tested."""

    start: Callable[[str, dict[str, str]], Process]
    connect: Callable[[dict[str, str]], Scout]
    now: Callable[[], datetime] = lambda: datetime.now(IST)
    env: Callable[[], dict[str, str]] = read_env
    session: Callable[[], float] = kite_changed
    done: dict[str, Hashable] = field(default_factory=dict)
    wait: dict[str, datetime] = field(default_factory=dict)  # not before this time
    kite: Running | None = None
    web: Running | None = None
    refused: float | None = None  # the state of the Kite file with which Kite refused
    up: bool = False
    filled: bool = False  # the stocks of your list were there in the round before

    def due(self, env: dict[str, str], ready: bool) -> dict[str, Hashable]:
        """What should have been done by now, each with a mark that changes when it is due again."""
        now = self.now()
        files = tuple(sorted((p.name, p.stat().st_mtime) for p in TRADES.glob("*.csv")))
        companies = classes.SIZES.read_bytes() if classes.SIZES.exists() else b""
        marks: dict[str, Hashable] = {
            "sync": (last_complete_day(now), UNIVERSE.read_bytes(), companies, env.get("STOCKS"))
        }
        if ready:  # the others belong to stocks, so the stocks must be there first
            marks["sizes"] = now.date()
            if files:
                marks["trades"] = files
            if 7 <= now.hour < 23 or "news" not in self.done:
                marks["news"] = (now.date(), now.hour)
            if env.get("INDIANAPI_KEY"):
                marks["accounts"] = (now.date(), env["INDIANAPI_KEY"])
        open_again = {k: m for k, m in marks.items() if self.done.get(k) != m}
        return {k: m for k, m in open_again.items() if now >= self.wait.get(k, now)}

    def finished(self, r: Running) -> bool:
        code = r.process.poll()
        if code is None:
            return False
        now = self.now()
        if r.stopped:
            pass
        elif code == 0:
            self.wait.pop(r.name, None)
            self.refused = None if r.name in ("sync", "live") else self.refused
            if r.name != "live":
                self.done[r.name] = r.mark
            else:
                self.wait["live"] = now + timedelta(minutes=1)
        elif code == NEEDS_LOGIN and r.name in ("sync", "live"):
            self.refused = self.session()
            self.wait["login"] = now + timedelta(minutes=AGAIN["login"])
        else:
            self.wait[r.name] = now + timedelta(minutes=AGAIN.get(r.name, 30))
        log.info("finished", what=r.name, exit_code=code)
        return True

    def may_use_kite(self) -> bool:
        """After a refusal only a new sign-in helps, or some minutes if Kite itself was not reachable."""
        return (
            self.refused is None
            or self.session() != self.refused
            or self.now() >= self.wait.get("login", self.now())
        )

    def run(self, name: str, mark: Hashable, env: dict[str, str]) -> Running:
        log.info("started", what=name)
        return Running(name, mark, self.start(name, env))

    def tick(self) -> None:
        env = self.env()
        try:
            if not env.get("INGEST_KEY"):
                raise ValueError("there is no .env yet")
            scout = self.connect(env)
            states = scout.call("GET", "/sync-state")
        except (httpx.HTTPError, ValueError) as exc:
            if self.up:
                log.info("waiting", reason=f"Stock Scout does not answer ({type(exc).__name__})")
            self.up = False
            return
        if not self.up:
            log.info("connected", stocks=len(states))
        self.up = True
        ready = bool({s["symbol"] for s in states} & set(read_universe(UNIVERSE)))
        if self.filled and not ready:  # the database was deleted or filled with invented stocks
            self.done.clear()
            self.wait.clear()
        self.filled = ready
        if self.kite and self.finished(self.kite):
            self.kite = None
        if self.web and self.finished(self.web):
            self.web = None
        due = self.due(env, ready)
        sync = due.pop("sync", None)
        if sync and self.kite and self.kite.name == "live":
            self.kite.stopped = True
            self.kite.process.terminate()  # both together would ask Kite more often than it allows
        if not self.kite and self.may_use_kite():
            if sync:
                self.kite = self.run("sync", sync, env)
            elif ready and market_open(self.now()) and self.now() >= self.wait.get("live", self.now()):
                self.kite = self.run("live", None, env)
        if not self.web and due:
            name = next(iter(due))
            self.web = self.run(name, due[name], env)
        self.report(scout, states)

    def report(self, scout: Scout, states: list[dict[str, Any]]) -> None:
        """One line for the web page. If it cannot be delivered, nothing is lost."""
        login = self.refused is not None and not self.kite
        loading = bool(self.web or (self.kite and self.kite.name == "sync"))
        filled = sum(1 for s in states if s["last_date"])
        failed = [k for k, t in self.wait.items() if k not in ("login", "live") and t > self.now()]
        if login:
            text = "Kite wants you to sign in. Run this in a terminal: kite auth login"
        elif self.kite and self.kite.name == "sync":
            text = (
                f"Loading prices: {filled:,} of {len(states):,} stocks, the largest companies first"
                if filled < len(states)
                else "Updating prices"
            )
        elif self.web:
            text = f"Loading {self.web.name}"
        elif self.kite:
            text = "Live prices are on"
        else:
            text = f"Not loaded, will be tried again: {', '.join(failed)}" if failed else ""
        try:
            scout.call("PUT", "/loader", {"text": text, "login": login, "busy": loading})
        except httpx.HTTPError as exc:
            log.warning("page_not_told", error=type(exc).__name__)


def start(name: str, env: dict[str, str]) -> Process:
    options = [str(p) for p in sorted(TRADES.glob("*.csv"))] if name == "trades" else []
    settings = {k: env[k] for k in ("INGEST_KEY", "INDIANAPI_KEY", "STOCKS") if k in env}
    module, *fixed = PROGRAMS[name]
    return subprocess.Popen(  # noqa: S603 - fixed programs of this project
        [sys.executable, "-m", f"scout.collector.{module}", *fixed, *options],
        env=os.environ | settings | {"SCOUT_URL": address(env)},
    )


def address(env: dict[str, str]) -> str:
    return f"http://localhost:{env.get('PORT') or 8080}"


def main() -> int:
    configure_logging("loader")
    loader = Loader(start, lambda env: Scout(address(env), env["INGEST_KEY"]))
    log.info("ready", hint="waiting for docker compose up")
    try:
        while True:
            try:
                loader.tick()
            except Exception as exc:  # noqa: BLE001 - a surprise must not end a program that nobody watches
                log.error("round_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            time.sleep(PAUSE)
    except KeyboardInterrupt:
        return 0
    finally:
        for r in (loader.kite, loader.web):
            if r and r.process.poll() is None:
                r.process.terminate()


if __name__ == "__main__":
    sys.exit(main())
```


**`scripts/loader.sh`**

```bash
#!/usr/bin/env bash
# Loads real data by itself whenever Stock Scout runs. Install it once:
#   scripts/loader.sh install      start it now and at every login to this computer
#   scripts/loader.sh status       is it running, and what did it do last
#   scripts/loader.sh log          follow what it does (Ctrl+C ends the view, not the loader)
#   scripts/loader.sh stop | start | restart
#   scripts/loader.sh uninstall
#   scripts/loader.sh run          run it in this terminal instead, for computers without systemd
set -euo pipefail
cd "$(dirname "$0")/.."
here="$PWD" name=stock-scout-loader
unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$name.service"
case "${1:-help}" in
  install)
    kite="$(command -v kite || true)"
    [[ -n "$kite" ]] || { echo "kite is not installed or not on PATH (docs/02-install-tools.md)"; exit 1; }
    [[ -x .venv/bin/python ]] || { echo "there is no .venv in $here (step 1)"; exit 1; }
    systemctl --user show-environment >/dev/null 2>&1 || { echo "no systemd here. Keep this open in a terminal instead: scripts/loader.sh run"; exit 1; }
    mkdir -p "$(dirname "$unit")" data/trades
    safe() { printf '%s' "${1//%/%%}"; } # systemd reads % as a placeholder
    cat > "$unit" <<UNIT
[Unit]
Description=Stock Scout: loads real data while the containers run
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$(safe "$here")
Environment="PATH=$(safe "$(dirname "$kite"):/usr/local/bin:/usr/bin:/bin")" "KITE_BIN=$(safe "$kite")"
ExecStart="$(safe "$here/.venv/bin/python")" -m scout.collector.loader
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable "$name"
    systemctl --user restart "$name"
    echo "The loader runs. From now on, docker compose up is enough. Once a day: kite auth login" ;;
  status) systemctl --user --no-pager --lines=15 status "$name" ;;
  log) exec journalctl --user -u "$name" -n 50 -f ;;
  start | stop | restart) systemctl --user "$1" "$name" ;;
  uninstall)
    systemctl --user disable --now "$name" || true
    rm -f "$unit"
    systemctl --user daemon-reload ;;
  run) exec .venv/bin/python -m scout.collector.loader ;;
  *) sed -n '2,9p' scripts/loader.sh ;;
esac
```


**`tests/unit/test_loader.py`**

```python
"""The loader with a clock of its own and invented programs. Nothing is really started."""

import os
from datetime import datetime, timedelta

import httpx
import pytest

from scout.collector import loader
from scout.collector.loader import IST, Loader, read_env

EVENING = datetime(2026, 12, 28, 19, 0, tzinfo=IST)  # a Monday
TRADING = datetime(2026, 12, 28, 10, 0, tzinfo=IST)


class Program:
    def __init__(self):
        self.code, self.ended = None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.ended, self.code = True, -15


class World:
    """The computer: containers, database, Kite's file and the clock."""

    def __init__(self, at=EVENING):
        self.at, self.up, self.stocks, self.session = at, True, {}, 1.0
        self.env = {"INGEST_KEY": "k"}
        self.started, self.reports = [], []
        self.loader = Loader(
            self.start, lambda _: self, lambda: self.at, lambda: self.env, lambda: self.session
        )

    def start(self, name, _):
        self.started.append((name, Program()))
        return self.started[-1][1]

    def call(self, method, path, body=None):
        if not self.up:
            raise httpx.ConnectError("down")
        if method == "PUT":
            self.reports.append(body)
            return None
        return [{"symbol": s, "last_date": d} for s, d in self.stocks.items()]

    def tick(self, seconds=10, times=1):
        for _ in range(times):
            self.loader.tick()
            self.at += timedelta(seconds=seconds)

    def finish(self, name, code=0):
        program = next(p for n, p in reversed(self.started) if n == name)
        program.code = code
        if name == "sync" and code == 0:
            self.stocks = {"AAA": "2026-12-28", "BBB": "2026-12-28"}

    def names(self):
        return [n for n, _ in self.started]


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    (tmp_path / "universe.csv").write_text("Symbol\nAAA\nBBB\n")
    (tmp_path / "trades").mkdir()
    monkeypatch.setattr(loader, "UNIVERSE", tmp_path / "universe.csv")
    monkeypatch.setattr(loader, "TRADES", tmp_path / "trades")
    monkeypatch.setattr(loader.classes, "SIZES", tmp_path / "sizes.csv")
    return tmp_path


def fill(w):
    """Everything succeeds at once."""
    for _ in range(12):
        w.tick()
        for name, p in w.started:
            if p.code is None and name != "live":
                w.finish(name)


def test_an_empty_database_is_filled_in_the_right_order(folder):
    (folder / "trades" / "2025.csv").write_text("x")
    w = World()
    w.env["INDIANAPI_KEY"] = "secret"
    w.tick(times=3)
    assert w.names() == ["sync"]  # nothing else makes sense without stocks
    fill(w)
    assert w.names() == ["sync", "sizes", "trades", "news", "accounts"]
    assert w.reports[-1] == {"text": "", "login": False, "busy": False}


def test_other_downloads_do_not_wait_for_all_prices():
    w = World()
    w.tick()
    w.stocks = {"AAA": "2026-12-28", "BBB": None}  # the sync sends the list first, then the prices
    w.tick()
    assert (
        w.names() == ["sync", "sizes"]
        and w.reports[-1]["text"] == "Loading prices: 1 of 2 stocks, the largest companies first"
    )


def test_it_waits_for_the_containers_and_for_a_restart():
    w = World()
    w.up = False
    w.tick(times=5)
    assert w.names() == []
    w.up = True
    fill(w)
    before = len(w.started)
    w.up = False
    w.tick(times=3)
    w.up = True
    w.tick(times=3)
    assert len(w.started) == before  # the data is still there


def test_a_deleted_database_is_filled_again():
    w = World()
    fill(w)
    w.stocks = {}
    w.started.clear()
    fill(w)
    assert w.names() == ["sync", "sizes", "news"]


def test_a_refused_session_waits_for_the_sign_in():
    w = World()
    w.tick()
    w.finish("sync", 2)
    w.tick(times=6)
    assert w.names() == ["sync"] and w.reports[-1]["login"] and "kite auth login" in w.reports[-1]["text"]
    w.session = 2.0  # the person signed in
    w.tick()
    assert w.names() == ["sync", "sync"]


def test_without_a_sign_in_kite_is_asked_every_ten_minutes_only():
    w = World()
    for _ in range(60 * 6):  # an hour
        w.tick()
        if w.started[-1][1].code is None:
            w.finish("sync", 2)
    assert 5 <= len(w.started) <= 7


def test_a_failure_is_tried_again_later_and_named():
    w = World()
    fill(w)
    w.at += timedelta(hours=1)
    w.started.clear()
    w.tick()
    w.finish("news", 1)
    w.tick(times=2)
    assert w.names() == ["news"] and "news" in w.reports[-1]["text"]
    w.at += timedelta(minutes=30)
    w.tick()
    assert w.names() == ["news", "news"]


def test_live_prices_run_during_market_hours_and_step_aside_for_a_sync(folder):
    w = World(TRADING)
    fill(w)
    live = dict(w.started)["live"]
    assert w.names().count("live") == 1 and w.reports[-1]["text"] == "Live prices are on"
    (folder / "universe.csv").write_text("Symbol\nAAA\nBBB\nCCC\n")
    w.tick(times=2)
    assert live.ended and w.names()[-1] == "sync"
    assert w.reports[-1]["busy"]
    w.finish("sync")
    w.tick(times=2)
    assert w.names()[-1] == "live"


def test_the_next_evening_brings_the_next_prices():
    w = World()
    fill(w)
    w.started.clear()
    w.at = EVENING.replace(day=29, hour=15, minute=50)
    w.tick()
    assert "sync" not in w.names()
    w.at = EVENING.replace(day=29, hour=16, minute=1)
    w.tick()
    assert "sync" in w.names()


def test_a_list_that_kite_does_not_know_does_not_loop():
    w = World()
    w.tick()
    w.started[0][1].code = 0  # finished, but none of the stocks exist
    w.tick(times=20)
    assert w.names() == ["sync"]


def test_env_is_read_without_a_shell(tmp_path):
    p = tmp_path / ".env"
    assert read_env(p) == {}
    p.write_text("# comment=1\nPORT=8070\nINGEST_KEY=a=b\n\n")
    assert (
        read_env(p) == {"PORT": "8070", "INGEST_KEY": "a=b"}
        and loader.address(read_env(p)) == "http://localhost:8070"
    )


def test_only_the_date_of_kites_file_is_used(tmp_path, monkeypatch):
    f = tmp_path / "config.json"
    monkeypatch.setenv("KITE_CONFIG", str(f))
    assert loader.kite_changed() == 0
    f.write_text("secret")
    os.chmod(f, 0)
    assert loader.kite_changed() > 0


def test_a_new_list_of_companies_or_another_choice_starts_a_sync(folder):
    w = World()
    fill(w)
    w.started.clear()
    loader.classes.write_sizes({"NEW": "Small"}, loader.classes.SIZES)
    w.tick()
    assert w.names() == ["sync"]
    w.finish("sync")
    w.tick(times=2)
    w.env["STOCKS"] = "list"
    w.tick(times=2)
    assert w.names() == ["sync", "sync"]
```


## 7. Everyday commands

| Task | Command |
|---|---|
| Stop, keep the data | `docker compose down` |
| Start again | `docker compose up -d --wait` |
| Logs of one service | `docker compose logs -f worker` |
| Follow one request | `docker compose logs \| grep REQUEST_ID` |
| After a change in `plugins/` | Nothing, it is loaded by itself |
| After any other code change | `docker compose up -d --build --wait` |
| Delete everything, data included | `docker compose down --volumes` |

## Checkpoint

**`tests/e2e/test_system.py`**

```python
"""Uses the running system the way a browser does.

docker compose up -d --wait && scripts/sync.sh --demo
SCOUT_PASSWORD='your password' pytest -m e2e tests/e2e
"""

import os
import pathlib
import subprocess
import time

import httpx
import pytest

pytestmark = pytest.mark.e2e
URL = os.environ.get("SCOUT_URL", "http://localhost:8080")
HEADERS = {"x-requested-with": "stock-scout"}


class Patient(httpx.Client):
    """These tests make more than 120 requests a minute, so they wait when the rate limit says so."""

    def request(self, *args, **kwargs):
        for _ in range(8):
            r = super().request(*args, **kwargs)
            if r.status_code != 429:
                break
            time.sleep(10)
        return r


@pytest.fixture(scope="module")
def web():
    with Patient(base_url=URL, headers=HEADERS, timeout=130) as c:
        login = {"username": os.environ.get("SCOUT_USER", "admin"), "password": os.environ["SCOUT_PASSWORD"]}
        assert c.post("/api/login", json=login).status_code == 200
        yield c


def ask(web, question, **headers):
    r = web.post("/api/research", json={"question": question}, headers=headers)
    if r.status_code != 202:
        return r.json()["detail"]
    for _ in range(120):
        job = web.get(f"/api/research/{r.json()['job_id']}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.5)
    raise AssertionError("no answer in a minute")


def test_closed_without_a_session():
    for path in ("/api/strategies", "/api/holdings", "/api/ingest/sync-state"):
        assert httpx.get(URL + path).status_code == 401
    for path in ("/metrics", "/readyz", "/docs", "/openapi.json", "/static/../app.py"):
        assert httpx.get(URL + path).status_code == 404


def test_changes_need_the_request_header(web):
    r = httpx.post(URL + "/api/screens", json={"strategy_id": "golden_cross"}, cookies=dict(web.cookies))
    assert r.status_code == 403


def test_every_strategy_runs(web):
    strategies = web.get("/api/strategies").json()
    assert len([s for s in strategies if not s["custom"]]) >= 12
    for s in strategies:
        r = web.post("/api/screens", json={"strategy_id": s["id"], "min_turnover_cr": 0})
        assert r.status_code == 200 and r.json()["universe_size"] == 60, r.text


def test_the_original_request(web):
    """Stocks that did not cross the 200-day average and the all-time high."""
    r = web.post("/api/screens", json={"strategy_id": "below_200dma_and_ath", "limit": 200}).json()
    assert r["matched"] == len(r["rows"]) > 0
    for row in r["rows"]:
        m = row["metrics"]
        assert (
            m["close"] < m["sma200"] and m["sessions_below_sma200"] >= 20 and -60 <= m["pct_from_ath"] <= -20
        )


def test_custom_strategy_life_cycle(web):
    name = f"Test {time.time_ns()}"
    body = {"name": name, "rules": [{"any": [{"field": "rsi14", "op": "<", "value": 45}, {"field": "close", "op": ">", "other": "sma50"}]}]}  # fmt: skip
    created = web.post("/api/custom-strategies", json=body)
    assert created.status_code == 201
    assert web.post("/api/custom-strategies", json=body).status_code == 409
    sid = created.json()["id"]
    assert web.post("/api/screens", json={"strategy_id": sid}).json()["matched"] > 0
    assert web.delete(f"/api/custom-strategies/{sid}").status_code == 200
    assert web.post("/api/screens", json={"strategy_id": sid}).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"strategy_id": "golden_cross", "params": {"nope": 1}},
        {"strategy_id": "golden_cross", "extra_rules": [{"field": "pe_ratio", "op": "<", "value": 20}]},
        {
            "strategy_id": "golden_cross",
            "extra_rules": [{"field": "close; drop table", "op": "<", "value": 20}],
        },
        {"strategy_id": "golden_cross", "limit": 100000},
    ],
)
def test_bad_input_is_explained_not_crashed_on(web, body):
    r = web.post("/api/screens", json=body)
    assert r.status_code == 422 and r.json()["detail"]


def test_backtest(web):
    r = web.post("/api/backtests", json={"strategy_id": "momentum_12_1"})
    assert r.status_code == 200 and r.json()["months"] > 24 and r.json()["caveats"]


def test_graphs_of_every_period(web):
    seen = {}
    for r in ("1d", "5d", "1m", "6m", "1y", "5y", "all"):
        v = web.get("/api/chart/DEMO01", params={"range": r}).json()
        seen[r] = v["points"]["t"]
        assert len(seen[r]) > 15 and v["points"]["c"][-1] == v["price"], r
    assert seen["1d"][0].endswith("T09:15") and seen["1y"][0] > seen["5y"][0] > seen["all"][0]
    assert web.get("/api/chart/NOPE").status_code == 404
    assert web.get("/static/chart.js").status_code == 200


def test_the_backtest_shows_what_is_left_after_tax(web):
    body = {"strategy_id": "momentum_12_1", "min_turnover_cr": 0}
    r = web.post("/api/backtests", json=body | {"amount": 1_000_000}).json()["after_tax"]
    assert r["amount"] == 1_000_000 and r["after"]["value"] <= r["before"]["value"] and r["years"]
    refused = web.post("/api/backtests", json=body | {"sizes": ["Large"]})
    assert refused.status_code == 422 and "looking into the future" in refused.json()["detail"]


def test_sectors_and_sizes(web):
    there = web.get("/api/classes").json()
    assert sum(there["sector"].values()) == 60 and there["size"] == {"Large": 20, "Mid": 20, "Small": 20}
    body = {"strategy_id": "low_volatility_trend", "min_turnover_cr": 0, "limit": 100}
    everything = web.post("/api/screens", json=body).json()["rows"]
    large = web.post("/api/screens", json=body | {"sizes": ["Large"], "per_sector": 1}).json()["rows"]
    assert (
        large and {r["size"] for r in large} == {"Large"} and len({r["sector"] for r in large}) == len(large)
    )
    assert {r["symbol"] for r in large} <= {r["symbol"] for r in everything}


def test_the_loader_reports_to_the_page_with_its_key_only(web):
    text = pathlib.Path(".env").read_text()
    key = next(x.split("=", 1)[1] for x in text.splitlines() if x.startswith("INGEST_KEY="))
    report = {"text": "Loading prices: 1 of 2 stocks", "login": False, "busy": True}
    assert httpx.put(URL + "/api/ingest/loader", json=report).status_code == 401
    r = httpx.put(URL + "/api/ingest/loader", json=report, headers={"authorization": f"Bearer {key}"})
    assert r.status_code == 200 and web.get("/api/loader").json() == report


def test_the_tax_of_a_sale(web):
    held = {h["symbol"]: h["quantity"] for h in web.get("/api/holdings").json()}
    r = web.post("/api/tax", json={"lines": [{"symbol": s, "quantity": q} for s, q in held.items()]}).json()
    by = {x["symbol"]: x for x in r["lines"]}
    assert by["DEMO01"]["short_quantity"] == 0 and by["DEMO03"]["short_quantity"] == held["DEMO03"] / 2
    assert (
        by["DEMO02"]["wait"]["saves"] > 0 and not by["DEMO04"]["dates_known"] and r["tax_if_long"] < r["tax"]
    )


def test_chosen_stocks_on_the_past(web):
    top = web.post("/api/screens", json={"strategy_id": "momentum_12_1"}).json()["rows"]
    body = {"strategy_id": "momentum_12_1", "symbols": [r["symbol"] for r in top[:3]]}
    r = web.post("/api/backtests/stocks", json=body)
    assert r.status_code == 200, r.text
    t = r.json()
    assert len(t["stocks"]) == 3 and t["reading"] and t["prices"] == [] and len(t["horizons"]) == 3
    one = web.post("/api/backtests/stocks", json=body | {"symbols": ["DEMO01"]}).json()
    assert len(one["prices"]) > 24 and one["stocks"][0]["symbol"] == "DEMO01"
    assert web.post("/api/backtests/stocks", json=body | {"symbols": ["NOPE"]}).status_code == 422
    assert web.post("/api/advice/backtest/stocks", json={"symbols": ["DEMO01"]}).status_code == 200


def test_agents_answer_and_leave_a_trail(web):
    job = ask(web, "Which stocks did not cross the 200 day moving average and all time high?")
    assert job["status"] == "done" and job["result"]["screen"]["strategy_id"] == "below_200dma_and_ath"
    assert job["result"]["stocks"] and job["result"]["disclaimer"]
    assert [m["sender"] for m in job["messages"]][:3] == ["guard", "planner", "screener"]


def test_agents_refuse(web):
    assert "cannot place" in ask(web, "buy 10 shares of INFY for me")
    assert "password" in ask(web, "my password is hunter2, find stocks")
    assert ask(web, "what is the weather tomorrow")["status"] == "refused"


# ---------- plug-ins ----------
def wait_for(check, seconds=60):
    for _ in range(seconds * 2):
        if check():
            return
        time.sleep(0.5)
    raise AssertionError("it did not happen in time")


def test_drop_in_a_strategy_while_the_system_runs(web):
    """No rebuild, no restart. The same ID must then be gone again when the file is deleted."""
    file = pathlib.Path("plugins/strategies/e2e_drop_in.yaml")
    text = "name: Drop-in test\nidea: x\nrules:\n  - {field: close, op: '>', value: 0}\nrank_by: close\n"

    def works() -> set[int]:
        codes = {web.post("/api/screens", json={"strategy_id": "e2e_drop_in"}).status_code for _ in range(8)}
        time.sleep(1)
        return codes

    try:
        file.write_text(text)
        wait_for(lambda: works() == {200})
        # The calls above may all have reached the same replica, because connections are reused.
        # Give the other one time to load the good version too, or it has nothing to fall back to.
        time.sleep(15)
        file.write_text(text.replace("field: close", "field: nonsense"))
        status = lambda: next(p for p in web.get("/api/system").json()["plugins"] if "e2e" in p["file"])  # noqa: E731
        wait_for(lambda: status()["state"] == "previous version active")
        assert "nonsense" in status()["problems"][0]
        assert works() == {200}  # the last good version still answers
    finally:
        file.unlink()
    wait_for(lambda: works() == {404})


# ---------- idempotency ----------
def test_the_same_key_gives_the_same_answer(web):
    key = {"idempotency-key": f"e2e-{time.time_ns()}"}
    first = web.post("/api/research", json={"question": "golden cross"}, headers=key).json()
    second = web.post("/api/research", json={"question": "golden cross"}, headers=key).json()
    assert first["job_id"] == second["job_id"] and second["repeated"] is True
    assert web.post("/api/research", json={"question": "macd"}, headers=key).status_code == 422


# ---------- roles ----------
def person(name, role):
    password = "a-long-enough-password"
    command = ["docker", "compose", "exec", "-T", "gateway", "python", "-m", "scout.gateway.users"]
    subprocess.run(
        [*command, "add", name, role], input=f"{password}\n{password}\n", text=True, capture_output=True
    )
    c = Patient(base_url=URL, headers=HEADERS, timeout=60)
    assert c.post("/api/login", json={"username": name, "password": password}).status_code == 200
    return c


def test_roles(web):
    viewer, analyst = person("e2e-viewer", "viewer"), person("e2e-analyst", "analyst")
    screen = {"strategy_id": "golden_cross"}
    assert viewer.post("/api/screens", json=screen).status_code == 200
    assert viewer.post("/api/research", json={"question": "golden cross"}).status_code == 403
    assert viewer.post("/api/backtests", json=screen).status_code == 403
    for c in (viewer, analyst):
        assert c.post("/api/advice", json={"scope": "best"}).status_code == 403
        assert c.get("/api/holdings").status_code == c.get("/api/system").status_code == 403
    mine = web.post("/api/research", json={"question": "golden cross"}).json()["job_id"]
    theirs = analyst.post("/api/research", json={"question": "golden cross"}).json()["job_id"]
    assert analyst.get(f"/api/research/{mine}").status_code == 404
    assert web.get(f"/api/research/{theirs}").status_code == 200  # an admin sees all of them


def test_only_the_admin_learns_what_is_held(web):
    question = "Which stocks did not cross the 200 day moving average and all time high?"
    held = {h["symbol"] for h in web.get("/api/holdings").json()}
    assert held
    analyst = person("e2e-analyst", "analyst")
    answer = ask(analyst, question)["result"]
    assert not any(s["already_held"] for s in answer["stocks"])


# ---------- several strategies, allocations and order plans ----------
BLEND = {
    "strategy_id": "momentum_12_1",
    "more": [{"strategy_id": "low_volatility_trend"}, {"strategy_id": "breakout_52w_high"}],
}


def test_several_strategies_together(web):
    anyone = web.post("/api/screens", json=BLEND | {"limit": 200}).json()
    two = web.post("/api/screens", json=BLEND | {"need": 2, "limit": 200}).json()
    fit = [r["metrics"]["fit"] for r in anyone["rows"]]
    assert fit == sorted(fit, reverse=True) and 0 < min(fit) and max(fit) <= 100
    assert {r["symbol"] for r in two["rows"]} == {
        r["symbol"] for r in anyone["rows"] if len(r["matched_by"]) >= 2
    }


def test_a_saved_combination_runs_like_the_original(web):
    body = {
        "name": "Two of three",
        "need": 2,
        "parts": [{"strategy_id": BLEND["strategy_id"]}, *BLEND["more"]],
    }
    saved = web.post("/api/custom-strategies", json=body)
    assert saved.status_code == 201, saved.text
    try:
        a = web.post("/api/screens", json={"strategy_id": saved.json()["id"]}).json()
        b = web.post("/api/screens", json=BLEND | {"need": 2}).json()
        assert [r["symbol"] for r in a["rows"]] == [r["symbol"] for r in b["rows"]]
    finally:
        assert web.delete(f"/api/custom-strategies/{saved.json()['id']}").status_code == 200


@pytest.fixture
def plan(web):
    rows = web.post("/api/screens", json=BLEND).json()["rows"][:3]
    picks = [{"symbol": r["symbol"], "fit": r["metrics"]["fit"]} for r in rows]
    a = web.post(
        "/api/allocations", json={"picks": picks, "amount": 40_000, "method": "fit", "max_share_pct": 50}
    ).json()
    assert 0 < a.get("total", 0) <= 40_000, a
    body = {
        "lines": [{"symbol": x["symbol"], "quantity": x["quantity"]} for x in a["lines"] if x["quantity"]]
    }
    return body, {"idempotency-key": os.urandom(8).hex()}


def test_an_order_plan_is_made_once_and_can_be_cancelled(web, plan):
    body, key = plan
    first, second = (web.post("/api/order-plans", json=body, headers=key).json() for _ in range(2))
    assert first["id"] == second["id"] and first["status"] == "waiting"
    assert web.post("/api/order-plans", json=body).status_code == 422, "a plan without a key was accepted"
    assert web.post(f"/api/order-plans/{first['id']}/cancel").status_code == 200
    assert (
        next(p for p in web.get("/api/order-plans").json() if p["id"] == first["id"])["status"] == "cancelled"
    )


def ingest(method, path, body):
    key = next(x.split("=", 1)[1] for x in open(".env").read().splitlines() if x.startswith("INGEST_KEY="))
    r = httpx.request(
        method, f"{URL}/api/ingest{path}", headers={"authorization": f"Bearer {key}"}, json=body, timeout=30
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_sales_and_stop_losses_only_for_what_is_held(web):
    held = {h["symbol"]: h["quantity"] for h in web.get("/api/holdings").json()}
    symbol, quantity = next(iter(held.items()))

    def plan(kind, n, **line):
        body = {"kind": kind, "lines": [{"symbol": symbol, "quantity": n} | line]}
        return web.post("/api/order-plans", json=body, headers={"idempotency-key": os.urandom(8).hex()})

    assert plan("sell", int(quantity) + 1).status_code == 422
    for kind, line in (("sell", {}), ("stop", {"stop_pct": 10})):
        p = plan(kind, 1, **line)
        assert p.status_code == 201 and p.json()["kind"] == kind, p.text
        assert web.post(f"/api/order-plans/{p.json()['id']}/cancel").status_code == 200


def test_live_prices_accounts_and_news_reach_a_suggestion(web):
    subprocess.run(["scripts/live.sh", "--demo"], check=True)
    assert len(web.get("/api/quotes").json()) == 60
    ingest(
        "PUT",
        "/accounts",
        [{"symbol": "DEMO05", "source": "e2e", "data": {"acc_roce_pct": 40, "acc_pe": 11}}],
    )
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ingest(
        "PUT",
        "/news",
        [
            {
                "symbol": "DEMO05",
                "title": "Auditor resigns",
                "url": "https://example.com/e2e",
                "source": "e2e",
                "published": now,
            }
        ],
    )
    time.sleep(11)  # each screener looks for new figures every ten seconds
    (row,) = web.post("/api/advice", json={"symbols": ["DEMO05"]}).json()["rows"]
    assert row["live"] and row["accounts"] and "It earns more than 15% on the capital it uses" in row["for"]
    assert row["suggestion"] != "Consider buying" and "Auditor resigns" in row["against"][-1]
    rule = {"field": "acc_pe", "op": "<", "value": 12}
    screen = {
        "strategy_id": "momentum_12_1",
        "params": {"top_percent": 100, "min_momentum_pct": -100},
        "extra_rules": [rule],
    }
    assert [r["symbol"] for r in web.post("/api/screens", json=screen).json()["rows"]] == ["DEMO05"]
    assert web.post("/api/backtests", json=screen).status_code == 422
    assert web.post("/api/advice/backtest").json()["months"] > 24


def test_a_suggestion_is_explained_only_to_the_admin(web):
    symbol = web.get("/api/holdings").json()[0]["symbol"]
    before = web.post("/api/advice", json={"symbols": [symbol]}).json()["rows"][0]
    r = web.post("/api/advice/explain", json={"symbol": symbol})
    assert r.status_code == 202
    for _ in range(120):
        job = web.get(f"/api/research/{r.json()['job_id']}").json()
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.5)
    assert job["status"] == "done" and job["result"]["suggestion"] == before["suggestion"]
    assert (
        job["result"]["text"] or job["result"]["fallbacks"]
    )  # without a model, it says why there is no text
    analyst = person("e2e-analyst", "analyst")
    assert analyst.post("/api/advice/explain", json={"symbol": symbol}).status_code == 403


def test_the_way_to_claude_is_closed_without_its_key(web):
    empty = {"output": None}
    for key in ("wrong", "x" * 64):
        headers = {"authorization": f"Bearer {key}"}
        assert httpx.post(URL + "/api/claude/next", headers=headers).status_code == 401
    assert web.post("/api/claude/next").status_code == 401  # nor does a signed-in browser open it
    assert web.post(f"/api/claude/replies/{'0' * 8}-0000-0000-0000-{'0' * 12}", json=empty).status_code == 401


def test_the_browser_session_cannot_act_as_the_order_desk(web):
    for c in (web, httpx.Client(base_url=URL, headers=HEADERS)):
        assert c.get("/api/desk/plans").status_code == 401
```


```bash
scripts/sync.sh --demo
read -rsp 'Password: ' SCOUT_PASSWORD && export SCOUT_PASSWORD
.venv/bin/python -m pytest -q -m e2e
```

These tests expect the demo data, and leave two test users and some questions behind. They respect the rate limits, so more than about six runs an hour fail with "at most 30 questions an hour". Stop the loader before them (`scripts/loader.sh stop`), and start it afterwards; it then brings the real data back.
