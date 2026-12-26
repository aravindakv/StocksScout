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
