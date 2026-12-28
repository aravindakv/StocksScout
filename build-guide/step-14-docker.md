# Step 14: Everything together in Docker

**Goal:** the complete system with a load balancer and several copies of each service, started with one command.

**More about it:** `docs/11-docker.md`

## Create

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
    mem_limit: 512m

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


The program that creates all secrets:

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


Backup and restore:

**`scripts/backup.sh`**

```bash
#!/usr/bin/env bash
# Writes a compressed database dump to backups/ and keeps the newest 14.
#   scripts/backup.sh
#   scripts/backup.sh restore backups/scout-20260105-1830.dump
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" == "restore" ]]; then
  file="${2:?name the dump to restore}"
  [[ -f "$file" ]] || { echo "no such file: $file" >&2; exit 1; }
  read -r -p "Replace ALL data in the database with $file? Type yes: " answer
  [[ "$answer" == "yes" ]] || { echo "nothing changed"; exit 1; }
  docker compose stop gateway marketdata screener agents worker
  docker compose exec -T postgres pg_restore -U postgres -d scout --clean --if-exists --single-transaction < "$file"
  docker compose up -d
  exit 0
fi

umask 077 # the dump contains your holdings
mkdir -p backups
file="backups/scout-$(date +%Y%m%d-%H%M%S).dump"
docker compose exec -T postgres pg_dump -U postgres -d scout --format=custom > "$file.part"
mv "$file.part" "$file" # a dump that failed half way never gets the final name
ls -1t backups/scout-*.dump | tail -n +15 | xargs -r rm --
echo "wrote $file ($(du -h "$file" | cut -f1))"
```


```bash
chmod +x scripts/backup.sh
```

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


## Start

Stop everything from earlier steps first, and the finished version if it runs.

```bash
docker compose -f docker-compose.test.yml down
.venv/bin/python scripts/make_env.py               # choose a user name and a password
docker compose up -d --build --wait
docker compose ps
scripts/sync.sh --demo
```

Every service must be `healthy`. The first build takes some minutes.

## Test this step

```bash
read -rsp 'Password: ' SCOUT_PASSWORD && export SCOUT_PASSWORD
.venv/bin/python -m pytest -q -m e2e
```

If you chose another user name than `admin`, also run `export SCOUT_USER=your-name` first.

Expected: `29 passed`, after about two minutes. The tests use the system the way a browser does. They work with the invented stocks only.

## Test each service alone, inside Docker

| Service | Command | Expected |
|---|---|---|
| Load balancer and gateway | `curl -s -o /dev/null -w "%{http_code}" localhost:8080/` | 200 |
| Any service | `docker compose exec screener python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/readyz').read())"` | `ready` |
| Worker | `docker compose logs worker` | `worker_ready` |
| Database | `docker compose exec postgres pg_isready` | `accepting connections` |
| Backup | `scripts/backup.sh` | A new file in `backups/` |

## Try it by hand

Open <http://localhost:8080> and sign in. Combine strategies, ask the agents, run a backtest, tick stocks and look at an allocation. For live prices and headlines, use `scripts/live.sh --demo` and look at **Suggestions**.

## If it fails

| You see | Do this |
|---|---|
| `run scripts/make_env.py first` | There is no `.env` |
| A service is `unhealthy` | `docker compose logs SERVICE`, last lines first |
| `password authentication failed` | You created a new `.env`, but the database still has the old passwords: `docker compose down --volumes`, then start again |
| `port is already allocated` | Set `PORT=8070` in `.env` |
| `at most 60 questions an hour` in the tests | They respect the rate limits. Wait, or start again with `down --volumes` |

## Done

```bash
git add . && git commit -m "Step 14: Docker"
```

`.env` is in `.gitignore`. Check with `git status` that it is not listed.
