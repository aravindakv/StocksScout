# Step 15: Failures, autoscaling, monitoring

**Goal:** break the system on purpose and watch it recover.

**More about it:** `docs/12-resilience.md` has all drills with the results to expect

## Create

**`scripts/autoscale.py`**

```python
"""Adds and removes replicas of the running Compose project. Docker Compose has no autoscaler.

  python scripts/autoscale.py            run until Ctrl+C
  python scripts/autoscale.py --dry-run  only print the decisions

Gateway, screener and market data follow CPU use; the worker follows the length of the job queue. It runs on
the host, because a container that controls Docker would have full control of your computer.
"""

import argparse
import json
import math
import subprocess
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Policy:
    minimum: int
    maximum: int
    target: float  # CPU percent per replica, or waiting jobs per replica


POLICIES = {
    "gateway": Policy(2, 4, 60),
    "screener": Policy(2, 4, 60),
    "marketdata": Policy(1, 3, 60),
    "worker": Policy(1, 4, 2),
}
TOLERANCE = 0.1  # ignore deviations of less than 10%
CALM_CHECKS = 6  # scale in only after this many checks in a row agreed


def desired(policy: Policy, replicas: int, load_per_replica: float) -> int:
    """The formula of the Kubernetes Horizontal Pod Autoscaler: replicas * load / target."""
    ratio = load_per_replica / policy.target
    wanted = replicas if abs(ratio - 1) <= TOLERANCE else math.ceil(replicas * ratio)
    return max(policy.minimum, min(policy.maximum, wanted))


class Decider:
    """Scales out at once, and in only after a calm period, so that replicas do not flap."""

    def __init__(self) -> None:
        self.calm: dict[str, int] = {}

    def decide(self, service: str, replicas: int, load_per_replica: float) -> int:
        wanted = desired(POLICIES[service], replicas, load_per_replica)
        if wanted >= replicas:
            self.calm[service] = 0
            return wanted
        self.calm[service] = self.calm.get(service, 0) + 1
        if self.calm[service] < CALM_CHECKS:
            return replicas
        self.calm[service] = 0
        return replicas - 1  # one at a time


def compose(*args: str) -> str:
    done = subprocess.run(
        ["docker", "compose", *args], capture_output=True, text=True, check=True, timeout=300
    )
    return done.stdout


def running(service: str) -> list[str]:
    return compose("ps", "--status", "running", "--quiet", service).split()


def cpu_percent(ids: list[str]) -> float:
    done = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids],
        capture_output=True, text=True, check=True, timeout=60,
    )  # fmt: skip
    values = [float(json.loads(line)["CPUPerc"].rstrip("%")) for line in done.stdout.splitlines()]
    return sum(values) / len(values)


def queue_depth() -> int:
    command = 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli xlen jobs:research'
    return int(compose("exec", "-T", "redis", "sh", "-c", command).strip())


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--interval", type=float, default=10)
    args = parser.parse_args()
    decider = Decider()
    while True:
        for service in POLICIES:
            try:
                ids = running(service)
                if not ids:
                    continue  # stopped on purpose, or still starting
                load = queue_depth() / len(ids) if service == "worker" else cpu_percent(ids)
                wanted = decider.decide(service, len(ids), load)
                if wanted != len(ids):
                    now = time.strftime("%H:%M:%S")
                    print(f"{now} {service}: load {load:.1f} per replica, {len(ids)} -> {wanted}", flush=True)
                    if not args.dry_run:
                        compose("scale", "--no-deps", f"{service}={wanted}")
            except (subprocess.SubprocessError, ValueError, ZeroDivisionError) as exc:
                print(f"{service}: skipped this check ({type(exc).__name__})", flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("stopped")
```


**`deploy/prometheus/prometheus.yml`**

```yaml
global: { scrape_interval: 15s, evaluation_interval: 15s }
rule_files: [alerts.yml, objectives.yml]
scrape_configs:
  # DNS discovery finds every replica of a service, also the ones that autoscaling adds.
  - job_name: services
    dns_sd_configs:
      - { names: [gateway, marketdata, screener, agents, orders], type: A, port: 8000, refresh_interval: 10s }
  - job_name: worker
    dns_sd_configs:
      - { names: [worker], type: A, port: 9100, refresh_interval: 10s }
```


**`deploy/prometheus/alerts.yml`**

```yaml
groups:
  - name: stock-scout
    rules:
      - alert: CircuitOpen
        expr: max by (name) (circuit_breaker_state) == 2
        for: 1m
        annotations: { summary: "The circuit to {{ $labels.name }} is open" }
      - alert: HighErrorRate
        expr: >
          sum by (service) (rate(http_requests_total{status=~"5.."}[5m]))
          / sum by (service) (rate(http_requests_total[5m])) > 0.05
        for: 5m
        annotations: { summary: "More than 5% of the requests to {{ $labels.service }} fail" }
      - alert: SlowRequests
        expr: histogram_quantile(0.95, sum by (le, service) (rate(http_request_seconds_bucket{route!="/v1/backtests",route!="/api/backtests"}[5m]))) > 2
        for: 5m
        annotations: { summary: "One in twenty requests to {{ $labels.service }} takes over 2 seconds" }
      - alert: QueueBacklog
        expr: max(research_queue_depth) > 10
        for: 5m
        annotations: { summary: "Questions are waiting: add workers" }
      - alert: LlmBudgetAlmostUsed
        expr: max(llm_spend_today_usd) > 0.4
        annotations: { summary: "Over $0.40 of today's language-model budget is used" }
      - alert: ServiceDown
        expr: absent(up{job="worker"} == 1) or absent(up{job="services"} == 1)
        for: 2m
        annotations: { summary: "No healthy instance answers" }
```


**`deploy/prometheus/objectives.yml`**

```yaml
# Service level objectives. Each one has an indicator (what is measured), recorded under a name of
# its own, and an alert that fires when the objective is missed.
groups:
  - name: objectives
    interval: 1m
    rules:
      # 1. Availability: 99.5% of requests succeed, measured over 30 days.
      - record: slo:requests_good:ratio_30d
        expr: >
          1 - (sum(increase(http_requests_total{service="gateway",status=~"5.."}[30d])) or vector(0))
          / sum(increase(http_requests_total{service="gateway"}[30d]))
      - alert: AvailabilityObjectiveMissed
        expr: slo:requests_good:ratio_30d < 0.995
        for: 10m
        annotations: { summary: "Fewer than 99.5% of requests succeeded over 30 days" }

      # 2. Speed: 95% of screens finish within 0.5 seconds.
      - record: slo:screens_fast:ratio_1d
        expr: >
          sum(rate(http_request_seconds_bucket{service="gateway",route="/api/screens",le="0.5"}[1d]))
          / sum(rate(http_request_seconds_count{service="gateway",route="/api/screens"}[1d]))
      - alert: ScreensTooSlow
        expr: slo:screens_fast:ratio_1d < 0.95
        for: 10m
        annotations: { summary: "Fewer than 95% of screens finished within half a second" }

      # 3. Agents: 95% of questions are answered within 60 seconds.
      - record: slo:answers_fast:ratio_7d
        expr: sum(rate(research_job_seconds_bucket{le="60.0"}[7d])) / sum(rate(research_job_seconds_count[7d]))
      - alert: AnswersTooSlow
        expr: slo:answers_fast:ratio_7d < 0.95
        for: 10m
        annotations: { summary: "Fewer than 95% of questions were answered within a minute" }

      # 4. Freshness: prices are at most 4 days old, which allows for a long weekend.
      - record: slo:price_age_days
        expr: (time() - min(market_data_as_of_seconds > 0)) / 86400
      - alert: PricesTooOld
        expr: slo:price_age_days > 5 # the date counts from midnight, hence one day more
        annotations: { summary: "The newest prices are more than 4 days old: sign in to Kite and sync" }

      # 5. Honesty: at most 20% of the model's texts are rejected by the number check.
      - record: slo:grounding_passed:ratio_7d
        expr: >
          sum(increase(grounding_checks_total{result="passed"}[7d])) / sum(increase(grounding_checks_total[7d]))
      - alert: ModelInventsNumbers
        expr: slo:grounding_passed:ratio_7d < 0.8
        for: 10m
        annotations: { summary: "The critic rejects more than 20% of the texts: check model and prompt" }
```


**`tests/unit/test_autoscale.py`**

```python
from scripts.autoscale import CALM_CHECKS, POLICIES, Decider, desired


def test_formula_and_limits():
    p = POLICIES["screener"]  # 2 to 4 replicas, 60% CPU
    assert desired(p, 2, 90) == 3
    assert desired(p, 2, 64) == 2  # within the tolerance
    assert desired(p, 2, 500) == 4
    assert desired(p, 4, 1) == 2
    assert desired(POLICIES["worker"], 1, 7) == 4


def test_scales_out_at_once_and_in_slowly():
    d = Decider()
    assert d.decide("worker", 1, 6) == 3
    assert [d.decide("worker", 3, 0) for _ in range(CALM_CHECKS)] == [3] * (CALM_CHECKS - 1) + [2]


def test_a_new_peak_restarts_the_calm_period():
    d = Decider()
    for _ in range(CALM_CHECKS - 1):
        d.decide("worker", 3, 0)
    d.decide("worker", 3, 2)
    assert d.decide("worker", 3, 0) == 3
```


**`tests/load/locustfile.py`**

```python
"""Load test:  SCOUT_PASSWORD=... locust -f tests/load/locustfile.py --headless -u 10 -r 5 -t 60s -H http://localhost:8080

Rate limits stop a single user at 120 requests a minute, so raise them for this test:
  USER_REQUESTS_PER_MINUTE=100000 docker compose up -d gateway
"""

import os
import random

from locust import HttpUser, between, task

STRATEGIES = ["below_200dma_and_ath", "golden_cross", "momentum_12_1", "rsi_pullback", "volume_surge"]


class Visitor(HttpUser):
    wait_time = between(0.2, 1)

    def on_start(self):
        self.client.headers["x-requested-with"] = "stock-scout"
        r = self.client.post(
            "/api/login", json={"username": "admin", "password": os.environ["SCOUT_PASSWORD"]}
        )
        r.raise_for_status()

    @task(10)
    def screen(self):
        self.client.post("/api/screens", json={"strategy_id": random.choice(STRATEGIES)})

    @task(2)
    def list_strategies(self):
        self.client.get("/api/strategies")
```


## Test this step

```bash test
.venv/bin/python -m pytest -q tests/unit/test_autoscale.py
```

Expected: `3 passed`.

## Drills, each on its own

The system from step 14 must be running. Between two drills, repair everything with `docker compose up -d --wait`.

| Drill | Break it | Expected |
|---|---|---|
| Load balancing | Reload the page some times, then `docker compose logs loadbalancer \| grep -o '"replica":"[^"]*"' \| sort \| uniq -c` | Both gateways have answered |
| A gateway dies | `docker kill stock-scout-gateway-1` | The page still works |
| Market data stops | `docker compose stop marketdata`, wait 65 seconds, run a screen | It answers from the last copy and says so |
| A worker dies | Ask a question, then `docker kill stock-scout-worker-1 && docker compose up -d --wait` | Another worker takes over after five minutes |
| Too much work | `.venv/bin/python scripts/autoscale.py` in one terminal; `docker compose pause marketdata`; ask ten questions; `docker compose unpause marketdata` | Workers go from 1 to 4, later back |
| Monitoring | `docker compose --profile monitoring up -d`, open <http://localhost:9090> | The query `up` shows every copy |

## Done

```bash
git add . && git commit -m "Step 15: resilience"
```
